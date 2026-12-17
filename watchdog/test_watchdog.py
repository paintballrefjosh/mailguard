"""Run with: python3 -m unittest discover -s watchdog"""

import contextlib
import io
import unittest

import watchdog


def container(service, status="running", health="healthy", depends=""):
    state = {"Status": status}
    if health:
        state["Health"] = {"Status": health}
    return {
        "Id": f"id-{service}",
        "State": state,
        "Config": {"Labels": {
            watchdog.SERVICE_LABEL: service,
            watchdog.DEPENDS_LABEL: depends,
        }},
    }


class FakeDocker:
    def __init__(self, *containers):
        self.containers = list(containers)
        self.calls = []
        self.fail = False

    def project_containers(self, _project):
        return self.containers

    def _act(self, *call):
        self.calls.append(call)
        if self.fail:
            raise RuntimeError("HTTP 500: did not receive an exit event")

    def start(self, container_id):
        self._act("start", container_id)

    def restart(self, container_id):
        self._act("restart", container_id)

    def exec_detached(self, container_id, command):
        self._act("exec", container_id, tuple(command))


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def make(self, *containers):
        docker = FakeDocker(*containers)
        dog = watchdog.Watchdog(docker, "test", clock=lambda: self.now)
        return docker, dog

    def run_for(self, dog, seconds, step=15):
        for _ in range(0, seconds + 1, step):
            dog.tick()
            self.now += step

    def test_healthy_stack_is_left_alone(self):
        docker, dog = self.make(container("mariadb"), container("nginx", health=None))
        self.run_for(dog, 900)
        self.assertEqual(docker.calls, [])

    def test_stopped_container_is_started_only_after_grace(self):
        docker, dog = self.make(container("clamav", "exited", "unhealthy"))
        self.run_for(dog, 45)
        self.assertEqual(docker.calls, [])
        self.run_for(dog, 15)
        self.assertEqual(docker.calls, [("start", "id-clamav")])

    def test_unhealthy_container_is_restarted_after_longer_grace(self):
        docker, dog = self.make(container("amavis", health="unhealthy"))
        self.run_for(dog, 105)
        self.assertEqual(docker.calls, [])
        self.run_for(dog, 15)
        self.assertEqual(docker.calls, [("restart", "id-amavis")])

    def test_starting_container_is_not_restarted(self):
        docker, dog = self.make(container("clamav", health="starting"))
        self.run_for(dog, 900)
        self.assertEqual(docker.calls, [])

    def test_waits_for_dependencies(self):
        db = container("mariadb", health="starting")
        api = container("backend", "exited", None,
                        depends="mariadb:service_healthy:false")
        docker, dog = self.make(db, api)
        self.run_for(dog, 300)
        self.assertEqual(docker.calls, [])
        db["State"]["Health"]["Status"] = "healthy"
        dog.tick()
        self.assertEqual(docker.calls, [("start", "id-backend")])

    def test_started_dependency_does_not_need_to_be_healthy(self):
        api = container("backend", health="unhealthy")
        amavis = container("amavis", "exited", None,
                           depends="backend:service_started:false")
        docker, dog = self.make(api, amavis)
        self.run_for(dog, 60)
        self.assertIn(("start", "id-amavis"), docker.calls)

    def test_failed_actions_are_retried_with_capped_backoff(self):
        docker, dog = self.make(container("mariadb", health="unhealthy"))
        docker.fail = True
        times = []
        for _ in range(120):
            before = len(docker.calls)
            dog.tick()
            if len(docker.calls) > before:
                times.append(self.now)
            self.now += 15
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertEqual(gaps[:4], [60, 120, 240, 300])
        self.assertEqual(max(gaps), 300)

    def test_failed_restart_that_leaves_container_stopped_is_started(self):
        db = container("mariadb", health="unhealthy")
        docker, dog = self.make(db)
        docker.fail = True
        self.run_for(dog, 120)
        db["State"]["Status"] = "exited"
        docker.fail = False
        self.run_for(dog, 75)
        self.assertEqual(docker.calls[-1], ("start", "id-mariadb"))

    def test_queue_flushed_once_per_recovery(self):
        amavis = container("amavis", health="starting")
        docker, dog = self.make(container("postfix"), amavis)
        flush = ("exec", "id-postfix", ("postqueue", "-f"))
        self.run_for(dog, 60)
        self.assertEqual(docker.calls, [])
        amavis["State"]["Health"]["Status"] = "healthy"
        self.run_for(dog, 60)
        self.assertEqual(docker.calls, [flush])
        amavis["State"]["Health"]["Status"] = "starting"
        dog.tick()
        amavis["State"]["Health"]["Status"] = "healthy"
        dog.tick()
        self.assertEqual(docker.calls, [flush, flush])

    def test_one_off_containers_are_ignored(self):
        job = container("backend", "exited", None)
        job["Config"]["Labels"][watchdog.ONEOFF_LABEL] = "True"
        docker, dog = self.make(job)
        self.run_for(dog, 300)
        self.assertEqual(docker.calls, [])


if __name__ == "__main__":
    unittest.main()
