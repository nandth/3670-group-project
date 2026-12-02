# in memory task storage for the CRUD api
# no http stuff in here, this is just the data and its validation

import threading

MAX_TITLE_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 500
DEFAULT_MAX_TASKS = 1000
EDITABLE_FIELDS = ("title", "description", "completed")


# my own exception types so api.py can tell "bad input" (400) apart from "store is full" (507)
# subclassing ValueError / RuntimeError means they still act like normal python errors
class TaskValidationError(ValueError):
    pass  # the fields sent for a task are wrong


class TaskCapacityError(RuntimeError):
    pass  # already holding the max number of tasks


def validate_task(data: dict) -> dict:
    # used by both POST (create) and PUT (full replacement)
    # title is required, description defaults to "" and completed defaults to False

    if "id" in data:
        raise TaskValidationError("Field 'id' is assigned by the server")

    unknown = []
    for field in data:
        if field not in EDITABLE_FIELDS:
            unknown.append(field)
    if len(unknown) > 0:
        unknown.sort()
        raise TaskValidationError("Unknown field: " + ", ".join(unknown))

    if "title" not in data:
        raise TaskValidationError("Field 'title' is required")

    title = data["title"]
    if not isinstance(title, str):
        raise TaskValidationError("Field 'title' must be a string")
    if title.strip() == "":
        raise TaskValidationError("Field 'title' must not be empty")
    if len(title) > MAX_TITLE_LENGTH:
        raise TaskValidationError("Field 'title' must be at most " + str(MAX_TITLE_LENGTH) + " characters")

    description = data.get("description", "")
    if not isinstance(description, str):
        raise TaskValidationError("Field 'description' must be a string")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise TaskValidationError(
            "Field 'description' must be at most " + str(MAX_DESCRIPTION_LENGTH) + " characters")

    completed = data.get("completed", False)
    if not isinstance(completed, bool):  # this rejects 0, 1, "true" and null
        raise TaskValidationError("Field 'completed' must be a boolean")

    return {"title": title, "description": description, "completed": completed}


class TaskStore:
    # tasks are kept in a dict by id
    # ONE lock covers the dict and the id counter, so 2 clients creating at the same time can never
    # get the same id, and nobody reads a half written task
    # every method hands back copies so the caller can turn them into json after the lock is released
    # ids are never reused after a delete

    def __init__(self, max_tasks: int = DEFAULT_MAX_TASKS):
        if max_tasks < 1:
            raise ValueError("max_tasks must be positive")

        self.max_tasks = max_tasks
        # only one thread can be inside a "with self.lock:" block at a time, every other thread
        # that gets there waits until the first one leaves the block
        self.lock = threading.Lock()
        self.tasks = {}
        self.next_id = 1

    def get_all(self) -> list:
        # reads need the lock too. without it a create could change the dict while were looping over it
        # and python would crash with "dictionary changed size during iteration"
        with self.lock:
            result = []
            for task_id in self.tasks:  # loop runs n times, n = number of tasks
                result.append(dict(self.tasks[task_id]))  # dict(...) makes a copy, not the real one
            return result

    def get_task(self, task_id: int):
        with self.lock:
            if task_id not in self.tasks:
                return None
            return dict(self.tasks[task_id])

    def create_task(self, data: dict) -> dict:
        fields = validate_task(data)  # validating is done OUTSIDE the lock to keep the locked part short

        with self.lock:
            if len(self.tasks) >= self.max_tasks:
                raise TaskCapacityError("Task limit of " + str(self.max_tasks) + " reached")

            task = {"id": self.next_id, "title": fields["title"],
                    "description": fields["description"], "completed": fields["completed"]}
            self.tasks[self.next_id] = task
            # still inside the lock so the next create gets a new id. if 2 threads could both read
            # next_id before either added 1, they would both get the same id (a race condition)
            self.next_id += 1

            return dict(task)

    def update_task(self, task_id: int, data: dict):
        # PUT replaces every editable field but keeps the id. returns None if the task doesnt exist
        fields = validate_task(data)

        with self.lock:
            if task_id not in self.tasks:
                return None

            task = {"id": task_id, "title": fields["title"],
                    "description": fields["description"], "completed": fields["completed"]}
            self.tasks[task_id] = task

            return dict(task)

    def delete_task(self, task_id: int) -> bool:
        with self.lock:
            # checking and deleting are in the same locked block so nobody can delete it in between
            if task_id not in self.tasks:
                return False

            del self.tasks[task_id]
            return True

    def reset(self):
        # empty everything and start ids at 1 again (for tests and demos)
        with self.lock:
            self.tasks = {}
            self.next_id = 1
