"""Docker jobs for real, with a tiny container of the linux-app-tester image."""
import os, pathlib, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
_tmp = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = os.environ["XDG_STATE_HOME"] = _tmp.name
from loadguard import jobs, memory
MB, OPTS = memory.MB, {"crit_pct": 2, "parallel": 9}
RUN = "docker run --rm --network none linux-app-tester "


def inspect(cid, what):
    return subprocess.run(["docker", "inspect", "-f", what, cid], capture_output=True, text=True).stdout.strip()


class DockerJobs(unittest.TestCase):
    def until(self, job, test, seconds=25):
        end = time.time() + seconds
        while time.time() < end:
            jobs.tick(OPTS)
            if test(jobs.get(job["id"])): return jobs.get(job["id"])
            time.sleep(.2)
        self.fail(jobs.get(job["id"]))

    def start(self, command):
        j = jobs.submit(command, 60 * MB, 1, _tmp.name)
        self.until(j, lambda j: jobs._containers(j))
        return j, jobs._containers(j)[0]

    def gone(self, cid):
        end = time.time() + 20
        while time.time() < end:
            if not inspect(cid, "{{.Id}}"): return
            time.sleep(.3)
        self.fail("container still there")

    def test_limit_pause_stop(self):
        j, cid = self.start("docker run --rm --network none linux-app-tester python3 -m timeit -n 1 -r 1 'import time;time.sleep(60)'")
        self.assertEqual(inspect(cid, "{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.NanoCpus}}"), f"{60*MB} {60*MB} 1000000000")
        self.assertTrue(jobs.pause(j["id"])); self.assertEqual(inspect(cid, "{{.State.Paused}}"), "true")
        jobs.stop(j["id"])
        self.assertEqual(self.until(j, lambda j: j["state"] in jobs.ENDED)["state"], jobs.STOPPED)
        self.gone(cid)

    def test_loop_and_script(self):
        f = pathlib.Path(_tmp.name) / "steps.sh"
        f.write_text("for i in 1 2; do " + RUN + "cat /sys/fs/cgroup/memory.max; done\n")
        j = jobs.submit("sh steps.sh; echo 'docker run x'", 60 * MB, 1, _tmp.name)
        j = self.until(j, lambda j: j["state"] in jobs.ENDED)
        self.assertEqual(jobs.log_tail(j["id"]).split("\n")[:3], [str(60 * MB), str(60 * MB), "docker run x"])

    def test_detached_container_is_still_the_job(self):
        j, cid = self.start("docker run -d --rm --network none linux-app-tester sleep 60")
        time.sleep(1.5); jobs.tick(OPTS)
        self.assertEqual(jobs.get(j["id"])["state"], jobs.RUNNING)
        jobs.stop(j["id"]); self.gone(cid)
        self.assertEqual(self.until(j, lambda j: j["state"] in jobs.ENDED)["state"], jobs.STOPPED)

    def test_over_limit(self):
        j = jobs.submit(RUN + "python3 -c 'x=[bytearray(4000000) for _ in range(60)]'", 60 * MB, 1, _tmp.name)
        j = self.until(j, lambda j: j["state"] in jobs.ENDED)
        self.assertEqual((j["state"], j["exit"]), (jobs.FAILED, 137))

    def test_in_a_chain(self):
        """The next step waits for a container in the background, and a container that fails ends the chain."""
        ids = [j["id"] for j in jobs.submit_chain(["docker run -d --rm --network none linux-app-tester sleep 3", RUN + "sh -c 'exit 5'", "touch ran-3"], 60 * MB, 1, _tmp.name)]
        self.until(jobs.get(ids[0]), lambda j: jobs._containers(j)); time.sleep(1); jobs.tick(OPTS)
        self.assertEqual([jobs.get(i)["state"] for i in ids], [jobs.RUNNING, jobs.WAITING, jobs.WAITING])
        self.until(jobs.get(ids[2]), lambda j: j["state"] in jobs.ENDED)
        self.assertEqual([(jobs.get(i)["state"], jobs.get(i)["exit"]) for i in ids], [(jobs.DONE, 0), (jobs.FAILED, 5), (jobs.NOT_RUN, None)])
        self.assertFalse((pathlib.Path(_tmp.name) / "ran-3").exists())


if __name__ == "__main__":
    unittest.main()
