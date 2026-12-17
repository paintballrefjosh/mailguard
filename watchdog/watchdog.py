#!/usr/bin/env python3
"""MailGuard watchdog: keeps the containers of its own Compose project running.

Docker's restart policies do not cover everything that has broken this stack:

* a container stopped through the API (including a restart that failed
  part-way) is never started again;
* unhealthy containers are not restarted;
* depends_on ordering is ignored when the Docker daemon restarts containers.

Each pass compares every container with the state it should be in, so a failed
action is simply retried (with backoff) until it works. Once Postfix and Amavis
are both healthy again, deferred mail is flushed.

Standard library only; talks to the Docker Engine API over its UNIX socket.
"""

import http.client
import json
import os
import signal
import socket
import sys
import time
from urllib.parse import quote

DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
DEPENDS_LABEL = "com.docker.compose.depends_on"
ONEOFF_LABEL = "com.docker.compose.oneoff"

# Services that must both be healthy before deferred mail can be delivered.
MAIL_PATH = ("postfix", "amavis")

DOWN_STATES = ("created", "exited", "dead")


def log(message):
    print(f"[watchdog] {time.strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Docker:
    def __init__(self, path=DOCKER_SOCK):
        self.path = path

    def request(self, method, url, body=None, timeout=30):
        conn = UnixHTTPConnection(self.path, timeout)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            payload = json.dumps(body) if body is not None else None
            conn.request(method, url, body=payload, headers=headers)
            response = conn.getresponse()
            data = response.read()
            # 304: the container is already in the requested state.
            if response.status >= 400:
                raise RuntimeError(
                    f"HTTP {response.status}: {data.decode(errors='replace').strip()}")
            if data and "json" in response.getheader("Content-Type", ""):
                return json.loads(data)
            return None
        finally:
            conn.close()

    def inspect(self, container_id):
        return self.request("GET", f"/containers/{container_id}/json")

    def project_containers(self, project):
        filters = quote(json.dumps({"label": [f"{PROJECT_LABEL}={project}"]}))
        listed = self.request("GET", f"/containers/json?all=1&filters={filters}")
        containers = []
        for item in listed:
            try:
                containers.append(self.inspect(item["Id"]))
            except RuntimeError:
                pass  # removed between the list and the inspect
        return containers

    def start(self, container_id):
        self.request("POST", f"/containers/{container_id}/start", timeout=90)

    def restart(self, container_id):
        self.request("POST", f"/containers/{container_id}/restart?t=30", timeout=120)

    def exec_detached(self, container_id, command):
        created = self.request(
            "POST", f"/containers/{container_id}/exec", body={"Cmd": command})
        self.request("POST", f"/exec/{created['Id']}/start", body={"Detach": True})


def service_of(container):
    return container["Config"]["Labels"].get(SERVICE_LABEL)


def health_of(container):
    """'healthy', 'unhealthy', 'starting', or None when there is no healthcheck."""
    return (container["State"].get("Health") or {}).get("Status")


def dependencies_of(container):
    """Parse Compose's label: 'name:condition:restart,...' -> [(name, condition)]."""
    label = container["Config"]["Labels"].get(DEPENDS_LABEL, "")
    result = []
    for entry in filter(None, label.split(",")):
        parts = entry.split(":")
        result.append((parts[0], parts[1] if len(parts) > 1 else "service_started"))
    return result


def is_ready(container, condition="service_healthy"):
    if container["State"]["Status"] != "running":
        return False
    if condition != "service_healthy":
        return True
    return health_of(container) in ("healthy", None)


class Watchdog:
    def __init__(self, docker, project, down_grace=60, unhealthy_grace=120,
                 max_backoff=300, stable_after=600, clock=time.monotonic):
        self.docker = docker
        self.project = project
        self.grace = {"down": down_grace, "unhealthy": unhealthy_grace}
        self.base_backoff = 60
        self.max_backoff = max_backoff
        self.stable_after = stable_after
        self.clock = clock
        self.bad_since = {}      # container id -> (problem, first seen)
        self.attempts = {}       # service -> actions since it was last stable
        self.next_allowed = {}   # service -> earliest time for the next action
        self.good_since = {}     # service -> first seen continuously healthy
        self.waiting_on = {}     # service -> unmet dependencies already logged
        self.mail_ready = False

    def tick(self):
        containers = [
            c for c in self.docker.project_containers(self.project)
            if service_of(c)
            and c["Config"]["Labels"].get(ONEOFF_LABEL, "False") != "True"
        ]
        by_service = {}
        for c in containers:
            by_service.setdefault(service_of(c), []).append(c)

        now = self.clock()
        seen = set()
        for container in containers:
            seen.add(container["Id"])
            self.check(container, by_service, now)
        for container_id in set(self.bad_since) - seen:
            del self.bad_since[container_id]

        self.flush_if_recovered(by_service)

    def check(self, container, by_service, now):
        service = service_of(container)
        status = container["State"]["Status"]

        if status in DOWN_STATES:
            problem = "down"
        elif status == "running" and health_of(container) == "unhealthy":
            problem = "unhealthy"
        else:
            self.bad_since.pop(container["Id"], None)
            if is_ready(container):
                self.note_good(service, now)
            else:
                self.good_since.pop(service, None)
            return

        self.good_since.pop(service, None)
        previous = self.bad_since.get(container["Id"])
        if not previous or previous[0] != problem:
            self.bad_since[container["Id"]] = (problem, now)
            log(f"{service} is {problem}")
            return
        if now - previous[1] < self.grace[problem]:
            return
        if now < self.next_allowed.get(service, 0):
            return

        unmet = [
            name for name, condition in dependencies_of(container)
            if not any(is_ready(c, condition) for c in by_service.get(name, []))
        ]
        if unmet:
            if self.waiting_on.get(service) != unmet:
                log(f"{service} is {problem}; waiting for {', '.join(unmet)}")
                self.waiting_on[service] = unmet
            return
        self.waiting_on.pop(service, None)
        self.recover(container, service, problem, now)

    def recover(self, container, service, problem, now):
        attempt = self.attempts.get(service, 0) + 1
        self.attempts[service] = attempt
        delay = min(self.base_backoff * 2 ** min(attempt - 1, 16), self.max_backoff)
        action = "start" if problem == "down" else "restart"
        log(f"{action} {service} (attempt {attempt})")
        try:
            getattr(self.docker, action)(container["Id"])
        except (OSError, RuntimeError, http.client.HTTPException) as error:
            log(f"{action} {service} failed, will retry in {delay}s: {error}")
        # Measured after the call, which can block for a long time.
        self.next_allowed[service] = self.clock() + delay

    def note_good(self, service, now):
        since = self.good_since.setdefault(service, now)
        if service in self.attempts and now - since >= self.stable_after:
            log(f"{service} has recovered")
            del self.attempts[service]
            self.next_allowed.pop(service, None)

    def flush_if_recovered(self, by_service):
        ready = all(
            any(is_ready(c) for c in by_service.get(name, [])) for name in MAIL_PATH)
        if ready and not self.mail_ready:
            postfix = next(c for c in by_service["postfix"] if is_ready(c))
            try:
                self.docker.exec_detached(postfix["Id"], ["postqueue", "-f"])
                log("mail path is healthy; flushed the mail queue")
            except (OSError, RuntimeError, http.client.HTTPException) as error:
                log(f"could not flush the mail queue, will retry: {error}")
                return
        self.mail_ready = ready


def own_project(docker):
    # A container's hostname defaults to its own ID.
    return docker.inspect(socket.gethostname())["Config"]["Labels"][PROJECT_LABEL]


def main():
    # As PID 1 the process ignores SIGTERM unless a handler is installed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    def setting(name, default):
        return int(os.environ.get(name) or default)

    interval = setting("WATCHDOG_INTERVAL", 15)
    docker = Docker()
    watchdog = None
    while True:
        try:
            if watchdog is None:
                watchdog = Watchdog(
                    docker, own_project(docker),
                    down_grace=setting("WATCHDOG_DOWN_GRACE", 60),
                    unhealthy_grace=setting("WATCHDOG_UNHEALTHY_GRACE", 120),
                    max_backoff=setting("WATCHDOG_MAX_BACKOFF", 300))
                log(f"watching Compose project '{watchdog.project}'")
            watchdog.tick()
        except Exception as error:  # never die: the daemon may just be busy
            log(f"check failed: {type(error).__name__}: {error}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
