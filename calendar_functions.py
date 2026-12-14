import datetime
import json
import logging
import os

from collections import defaultdict
from datetime import datetime, time
from dateutil.parser import isoparse
from googleapiclient.errors import HttpError
from typing import List, Set, Tuple, Any, Dict
from util import Calendar, read_file, write_file, GetEventsResult, GetTasksResult, skip_event
from zoneinfo import ZoneInfo

PHX = ZoneInfo("America/Phoenix")
logger = logging.getLogger(__name__)

# Marks a log line as an actual change to the Sync To calendar so the dashboard
# can surface the most recent one.
CHANGE = {"change": True}

def extract_ids(events) -> Set[str]:
    ids: Set[str] = set()
    for event in events: ids.add(event["id"]) 

    return ids

def delete_event(service, cal: Calendar, id: str):
    try:
        service.events().delete(
            calendarId=cal.id,
            eventId=id
        ).execute()
    except HttpError as e:
        if e.resp.status == 410:
            logger.warning(f"Event already deleted in {cal.name}")

def is_future_event(event):
    start = event.get("start", {})
    dt = start.get("dateTime") or start.get("date")
    if not dt: return False

    dt = isoparse(dt)
    dt = dt.replace(tzinfo=PHX) if dt.tzinfo is None else dt.astimezone(PHX)

    return dt >= datetime.combine(
        datetime.now(tz=PHX).date(), 
        time.min, 
        tzinfo=PHX)

def patchable_time(t):
    # Patch merges nested objects, so explicitly null the unused fields to allow
    # switching between all day ("date") and timed ("dateTime") events
    if "dateTime" in t:
        return {"date": None, "dateTime": t["dateTime"], "timeZone": t.get("timeZone")}
    return {"date": t.get("date"), "dateTime": None, "timeZone": None}

def get_events(service, calendars: Calendar | List[Calendar], name: str) -> GetEventsResult:
    if not isinstance(calendars, list): calendars = [calendars]

    sync_tokens = read_file(f"{name}_event_tokens")

    events = []
    logger.info("Starting to get events")
    for cal in calendars:
        page_token = None

        while True:
            events_result = service.events().list(
                calendarId=cal.id,
                singleEvents=True,
                maxResults=250,
                pageToken=page_token
            ).execute()
            fetched_events = events_result.get("items", [])
            events.extend(fetched_events)
            logger.info(f"Fetched {len(fetched_events)} events from {cal.name}")

            page_token = events_result.get("nextPageToken")
            if not page_token: 
                sync_token = events_result.get("nextSyncToken")
                if sync_token: sync_tokens[cal.id] = sync_token
                break

    logger.info("Finished fetching events")

    future_events = [event for event in events if is_future_event(event)]
    logging.info(f"Filtered {len(events)} events down to {len(future_events)} future events")
    return GetEventsResult(sync_tokens, future_events)

def reinit_expired_calendar_sync_token(service, cal: Calendar, sync_to: Calendar, name: str):
    get_events_result: GetEventsResult = get_events(service, cal, name)
    events = get_events_result.events

    mapping = read_file(f"{name}_events")

    try:
        for i, event in enumerate(events):
            event_id = event["id"]

            if event_id in mapping: 
                try:
                    delete_event(service, sync_to, mapping[event_id])
                except HttpError:
                    pass
                if event_id in mapping: mapping.pop(event_id)

            new_event = {
                "summary": event.get("summary", ""),
                "start": event["start"],
                "end": event["end"],
                "description": event.get("description", "")
            }

            if skip_event(name, event.get("summary", "")): 
                logging.info(f"[{i + 1}/{len(events)}] Skipping {event.get("summary", "(No title)")}")
                continue

            created_event = service.events().insert(
                calendarId=sync_to.id,
                body=new_event
            ).execute()
            logging.info(f"[{i + 1}/{len(events)}] {event.get("summary", "(No title)")} - {event.get("organizer", {}).get("displayName", "")}")

            mapping[event["id"]] = created_event["id"]

        logging.info("Finished reinitiating calendar")
        write_file(f"{name}_events", mapping)

        sync_tokens = get_events_result.sync_tokens
        write_file(f"{name}_event_tokens", sync_tokens)
        logging.info("Updated Sync Tokens")
    
    except Exception as e:
        logging.warning(f"Failed during reinitiating calendar: {e}")
        write_file(f"{name}_events", mapping)

def get_updated_events(service, calendars: Calendar | List[Calendar], sync_to: Calendar, name: str) -> GetEventsResult:
    if not isinstance(calendars, list): calendars = [calendars]

    sync_tokens = read_file(f"{name}_event_tokens")

    events = []
    logger.info("Starting to get updated events")
    for cal in calendars: 
        page_token = None
        sync_token = sync_tokens.get(cal.id)

        logger.info(f"Fetching updated events for {cal.name}")
        while True:
            try:
                events_result = service.events().list(
                    calendarId=cal.id,
                    singleEvents=True,
                    maxResults=250,
                    showDeleted=True,
                    pageToken=page_token,
                    syncToken=sync_token
                ).execute()
                fetched_events = events_result.get("items", [])
                events.extend(fetched_events)
                logger.info(f"Fetched {len(fetched_events)} updated events from {cal.name}")

                page_token = events_result.get("nextPageToken")
                if not page_token: 
                    sync_token = events_result.get("nextSyncToken")
                    if sync_token: sync_tokens[cal.id] = sync_token
                    break

            except HttpError as e:
                if e.resp.status == 410:
                    logger.warning(f"Sync token expired for {cal.name}")
                    reinit_expired_calendar_sync_token(service, cal, sync_to, name)
                    sync_tokens = read_file(f"{name}_event_tokens")
                    sync_token = sync_tokens.get(cal.id)
                else:
                    raise

    logger.info("Finished fetching events")

    return GetEventsResult(sync_tokens, events)

def init_sync_events(service, sync_from: List[Calendar], sync_to: Calendar, name: str) -> None:
    get_events_result: GetEventsResult = get_events(service, sync_from, name)
    sync_from_events = get_events_result.events
    logging.info(f"Fetched {len(sync_from_events)} sync from events")

    mapping = {}
    logging.info("Creating sync to events")

    try:
        for i, event in enumerate(sync_from_events):
            new_event = {
                "summary": event.get("summary", ""),
                "start": event["start"],
                "end": event["end"],
                "description": event.get("description", "")
            }

            if skip_event(name, event.get("summary", "")): 
                logging.info(f"[{i + 1}/{len(sync_from_events)}] Skipping {event.get("summary", "(No title)")}")
                continue

            created_event = service.events().insert(
                calendarId=sync_to.id,
                body=new_event
            ).execute()
            logging.info(f"[{i + 1}/{len(sync_from_events)}] {event.get("summary", "(No title)")} - {event.get("organizer", {}).get("displayName", "")}")

            mapping[event["id"]] = created_event["id"]

        logging.info("Finished syncing events")
        write_file(f"{name}_events", mapping)

        sync_tokens = get_events_result.sync_tokens
        write_file(f"{name}_event_tokens", sync_tokens)
        logging.info("Updated Sync Tokens")

    except Exception as e:
        logging.warning(f"Failed during syncing events: {e}")
        write_file(f"{name}_events", mapping)

def sync_events(service, sync_from: List[Calendar], sync_to: Calendar, name: str) -> None:
    get_events_result: GetEventsResult = get_updated_events(service, sync_from, sync_to, name)
    sync_from_events = get_events_result.events
    logger.info(f"Found {len(sync_from_events)} events to sync")
    if len(sync_from_events) == 0:
        logger.info("No changes found")
        return

    mapping = read_file(f"{name}_events")
    stored_sync_from_ids = set(mapping.keys())
    update_failed = False

    try:
        for i, event in enumerate(sync_from_events):
            event_id = event["id"]
            if event_id in stored_sync_from_ids:
                sync_to_event_id = mapping[event_id]

                if event["status"] == "cancelled":
                    logger.info(f"[{i + 1}/{len(sync_from_events)}] Sync From Event Deleted ({event_id}) - Deleting Sync To Event", extra=CHANGE)
                    
                    delete_event(service, sync_to, mapping[event_id])
                    if event_id in mapping: mapping.pop(event_id)
                else:
                    logger.info(f"[{i + 1}/{len(sync_from_events)}] {event.get("summary", "(No title)")}: Sync From Event Edited - Updating Sync To Event", extra=CHANGE)

                    start = event.get("start")
                    if start is None: 
                        logger.info(f"    Event has invalid start time - skipping")
                        continue
                    
                    end = event.get("end")
                    if end is None:
                        logger.info(f"    Event has invalid end time - skipping")
                        continue

                    
                    updated_info = {
                        "summary": event.get("summary", ""),
                        "start": patchable_time(start),
                        "end": patchable_time(end),
                        "description": event.get("description", "")
                    }

                    try:
                        updated_event = service.events().patch(
                            calendarId=sync_to.id,
                            eventId=sync_to_event_id,
                            body=updated_info
                        ).execute()
                    except HttpError as http_error:
                        logging.warning(f"[{i + 1}/{len(sync_from_events)}] {event.get("summary", "(No title)")}: Failed to Update Sync To Event {http_error}")
                        update_failed = True
            else:
                if event["status"] != "cancelled":
                    logger.info(f"[{i + 1}/{len(sync_from_events)}] {event.get("summary", "(No title)")}: Sync From Event Added - Creating Sync To Event", extra=CHANGE)

                    new_event = {
                        "summary": event.get("summary", ""),
                        "start": event["start"],
                        "end": event["end"],
                        "description": event.get("description", "")
                    }

                    created_event = service.events().insert(
                        calendarId=sync_to.id,
                        body=new_event
                    ).execute()

                    mapping[event_id] = created_event["id"]
                else:
                    logger.info(f"[{i + 1}/{len(sync_from_events)}]: Sync From Event Canceled - Skipping (Not in sync to)")

        logger.info("Finished syncing events")
        write_file(f"{name}_events", mapping)

        if update_failed:
            logging.warning("Some events failed to update - not updating sync tokens so they are retried")
            return

        sync_tokens = get_events_result.sync_tokens
        write_file(f"{name}_event_tokens", sync_tokens)
        logging.info("Updated Sync Tokens")

    except Exception as e:
        logging.warning(f"Failed during syncing events: {e}")
        write_file(f"{name}_events", mapping)

def is_future_task(task):
    now = datetime.now(tz=PHX).isoformat()
    day = now[:11] + "00:00:00.000Z"

    due_time = task["due"]
    return True if due_time >= day else False

def get_tasks(service) -> GetTasksResult:
    tasks_time = read_file("tasks_sync_time")

    tasks = []
    page_token = None
    logger.info("Starting to get tasks")
    
    while True:
        tasks_result = service.tasks().list(
            tasklist="@default",
            showHidden=True,
            showCompleted=True,
            maxResults=100,
            pageToken=page_token
        ).execute()
        task_items = tasks_result.get("items", [])
        tasks.extend(task_items)
        logging.info(f"Fetched {len(task_items)} tasks")

        page_token = tasks_result.get("nextPageToken")
        if not page_token: 
            tasks_time["tasks"] = datetime.now(tz=PHX).isoformat()
            break

    logger.info("Finished fetching tasks")

    future_tasks = [task for task in tasks if is_future_task(task)]
    logging.info(f"Filtered {len(tasks)} tasks down to {len(future_tasks)} future tasks")
    return GetTasksResult(tasks_time["tasks"], future_tasks)

def get_updated_tasks(tasks_service) -> GetTasksResult:
    tasks_time = read_file("tasks_sync_time")

    tasks = []
    logger.info("Starting to get updated tasks")
    page_token = None
    sync_time = tasks_time["tasks"]

    while True:
        tasks_result = tasks_service.tasks().list(
            tasklist="@default",
            showHidden=True,
            showCompleted=True,
            showDeleted=True,
            updatedMin=sync_time,
            pageToken=page_token
        ).execute()
        fetched_tasks = tasks_result.get("items", [])
        tasks.extend(fetched_tasks)
        logger.info(f"Fetched {len(fetched_tasks)} updated events")

        page_token = tasks_result.get("nextPageToken")
        if not page_token:
            tasks_time["tasks"] = datetime.now(tz=PHX).isoformat()
            break

    logger.info("Finished fetching tasks")

    return GetTasksResult(tasks_time["tasks"], tasks)

def init_sync_tasks(cal_service, tasks_service, sync_to: Calendar) -> None:
    now = datetime.now(tz=PHX).isoformat()
    day = now[:11] + "00:00:00.000Z"

    get_tasks_result: GetTasksResult = get_tasks(tasks_service)
    tasks = get_tasks_result.tasks

    # Sort tasks by their day
    sorted_tasks = defaultdict(list)
    logging.info(f"Processing {len(tasks)} tasks")
    for i, task in enumerate(tasks):
        due_time = task.get("due")
        sorted_tasks[due_time[:11] + "00:00:00.000Z"].append(task)
        logging.info(f"[{i + 1}/{len(tasks)}] {task["title"]} in day {due_time[:11]}")
    
    day_event_mapping = {}
    task_event_mapping = {}
    try:
        logging.info(f"Creating events for {sum(len(task_list) for task_list in sorted_tasks.values())} tasks")
        for i, (day, task_list) in enumerate(sorted_tasks.items()):
            formatted_task_list = []
            for task in task_list:
                if task["status"] == "completed":
                    formatted_task_list.append(f"\u2705 {task["title"]}")
                else:
                    formatted_task_list.append(f"\u274C {task["title"]}")
            new_task_list = "\n".join(formatted_task_list)

            new_event = {
                "summary": "TODO",
                "start": {"dateTime": day[:11] + "06:00:00.000", "timeZone" : "America/Phoenix"},
                "end": {"dateTime": day[:11] + "06:30:00.000", "timeZone" : "America/Phoenix"},
                "description": new_task_list
            }

            created_event = cal_service.events().insert(
                calendarId=sync_to.id,
                body=new_event
            ).execute()
            logging.info(f"Day [{i + 1}/{len(sorted_tasks.keys())}] added tasks\n{new_task_list}")
            
            day_event_mapping[day] = created_event["id"]
            for task in task_list: task_event_mapping[task["id"]] = created_event["id"]
            
        logging.info("Finished syncing tasks")
        write_file("days_events", day_event_mapping)
        write_file("tasks_events", task_event_mapping)

        sync_time = get_tasks_result.sync_time
        write_file("tasks_sync_time", {"tasks": sync_time})
        logging.info("Updated Sync Tokens")

    except Exception as e:
        logging.warning(f"Failed during syncing tasks: {e}")
        write_file("days_events", day_event_mapping)
        write_file("tasks_events", task_event_mapping)

def get_event(service, event_id: str, cal: Calendar):
    return service.events().get(
        calendarId=cal.id,
        eventId=event_id
    ).execute()

def get_task(service, task_id: str):
    return service.tasks().get(
        tasklist="@default",
        task=task_id
    ).execute() 

def remove_task(cal_service, sync_to: Calendar, event, task):
    todo_list = event.get("description", "").strip()
    new_todo_list = "\n".join(
        line for line in todo_list.splitlines()
        if line.lstrip("\u2705\u274C ").strip() != task["title"]
    )

    updated_event = cal_service.events().patch(
        calendarId=sync_to.id,
        eventId=event["id"],
        body={"description": new_todo_list}
    ).execute()

def sync_tasks(cal_service, tasks_service, sync_to: Calendar) -> None:
    get_tasks_result: GetTasksResult = get_updated_tasks(tasks_service)
    tasks = get_tasks_result.tasks
    logger.info(f"Found {len(tasks)} tasks to sync")
    if len(tasks) == 0:
        logger.info("No changes found")
        return

    days_events = read_file("days_events")
    stored_days = set(days_events.keys())

    tasks_events = read_file("tasks_events")
    stored_tasks = set(tasks_events.keys())

    for i, task in enumerate(tasks):
        try:
            day = task["due"][:11] + "00:00:00.000Z"
            if day in stored_days:
                event_id = days_events[day]

                if task.get("deleted"):
                    logger.info(f"[{i + 1}/{len(tasks)}] {task["title"]}: Task Deleted - Removing from TODO event", extra=CHANGE)

                    event = get_event(cal_service, event_id, sync_to)
                    remove_task(cal_service, sync_to, event, task)
                    if task["id"] in tasks_events: tasks_events.pop(task["id"])
                else:
                    task_id = task["id"]
                    if task_id in stored_tasks:
                        logger.info(f"[{i + 1}/{len(tasks)}] {task["title"]}: Task Updated - Placing in existing TODO event", extra=CHANGE)

                        old_event_id = tasks_events[task_id]
                        old_event = cal_service.events().get(
                            calendarId=sync_to.id,
                            eventId=old_event_id
                        ).execute()
                        remove_task(cal_service, sync_to, old_event, task)
                    else:
                        logger.info(f"[{i + 1}/{len(tasks)}] {task["title"]}: Task Created - Placing in existing TODO event", extra=CHANGE)

                    event = get_event(cal_service, event_id, sync_to)
                    todo_list = event.get("description", "")

                    new_todo_list = todo_list + f"\n{"\u2705" if task["status"] == "completed" else "\u274C"} {task["title"]}"
                    updated_event = cal_service.events().patch(
                        calendarId=sync_to.id,
                        eventId=days_events[day],
                        body={"description": new_todo_list}
                    ).execute()
                        
                    tasks_events[task_id] = event_id
                    stored_tasks = set(tasks_events.keys())
            else:
                task_id = task["id"]
                if task_id in stored_tasks:
                    logger.info(f"[{i + 1}/{len(tasks)}] {task["title"]}: Task Updated - Placing in new TODO event", extra=CHANGE)

                    old_event_id = tasks_events[task["id"]]
                    old_event = get_event(cal_service, old_event_id, sync_to)
                    remove_task(cal_service, sync_to, old_event, task)
                else:
                    logger.info(f"[{i + 1}/{len(tasks)}] {task["title"]}: Task Created - Placing in new TODO event", extra=CHANGE)
                    
                new_event = {
                    "summary": "TODO",
                    "start": {"dateTime": day[:11] + "06:00:00.000", "timeZone" : "America/Phoenix"},
                    "end": {"dateTime": day[:11] + "06:30:00.000", "timeZone" : "America/Phoenix"},
                    "description": f"{"\u2705" if task["status"] == "completed" else "\u274C"} {task["title"]}"
                }

                created_event = cal_service.events().insert(
                    calendarId=sync_to.id,
                    body=new_event
                ).execute()
                
                days_events[day] = created_event["id"]
                stored_days = set(days_events.keys())

                tasks_events[task_id] = created_event["id"]
                stored_tasks = set(tasks_events.keys())
    
        except Exception as e:
            name = task.get("title")
            logging.warning(f"Failed while syncing task: {name} - {e}")
            write_file("days_events", days_events)
            write_file("tasks_events", tasks_events)
            return

    logger.info("Finished syncing tasks")
    write_file("days_events", days_events)
    write_file("tasks_events", tasks_events)

    sync_time = get_tasks_result.sync_time
    write_file("tasks_sync_time", {"tasks": sync_time})
    logging.info("Updated Sync Tokens")

def clear_sync_to_calendar(name: str, service, calendar: Calendar):
    logging.info(f"Clearing calendar {calendar.name}")
    
    events = get_events(service, calendar, name).events
    logging.info(f"Clearing {len(events)} events")
    
    for i, event in enumerate(events):
        if event.get("summary") == "TODO": 
            logging.info(f"[{i + 1}/{len(events)}] Skipping TODO Event")
            continue
        service.events().delete(
            calendarId=calendar.id,
            eventId=event.get("id")
        ).execute()
        logging.info(f"[{i + 1}/{len(events)}] {event.get("summary", "(No title)")} - {event.get("organizer", {}).get("displayName", "")}")

    logging.info("Finished clearing events")

    write_file(f"{name}_events", {})
    logging.info("Removing mapping")

    write_file(f"{name}_event_tokens", {})
    logging.info(f"Removed {name} event sync tokens")

def clear_todo_events(service, calendar: Calendar):
    logging.info(f"Clearing TODO events in {calendar.name}")
    
    events = get_events(service, calendar, "journey").events
    for i, event in enumerate(events):
        if event.get("summary") == "TODO": 
            service.events().delete(
                calendarId=calendar.id,
                eventId=event.get("id")
            ).execute()
            logging.info(f"[{i + 1}/{len(events)}] {event.get("summary", "(No title)")} - {event.get("organizer", {}).get("displayName", "")}")
        else:
            logging.info(f"[{i + 1}/{len(events)}] Skipping non TODO event")

    logging.info("Finished clearing events")

    write_file("tasks_sync_time", {})
    logging.info("Removing tasks sync time")

    write_file("days_events", {})
    logging.info("Removing days events mapping")

    write_file("tasks_events", {})
    logging.info("Removing tasks events mapping")