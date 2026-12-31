# Load Guard

Warns before the memory of a Linux laptop runs out, and runs heavy jobs one at a time under a memory limit.
Everything stays on the computer; the app has no network code.

Version 0.1, an early version: warnings and pausing were tested with made-up readings, not yet in a real memory shortage.

## Start

    ./run.sh                 the window (closing it leaves the icon at the top of the screen)
    ./run.sh --background    only the icon

Needs Ubuntu 22.04 or newer with GTK 4 and libadwaita (already part of the desktop). No admin rights.

## Window

- **Memory**: how much is available, the last five minutes, and which programs hold it. Pause or close one.
- **Jobs**: running, waiting and ended jobs, what they wrote, how much they used.
- **History**: warnings and ended jobs. After a freeze: what held the memory in the minutes before.

## New job

- **The limit from the last run.** If the same command (or a job with the same name) is in the list, the window says what that run used
  and offers that plus some room. If that run was ended at its limit, it only knows "more than that", says so, and offers half as much again.
  Runs that failed or were stopped by hand say nothing about a full run and are passed over. Nothing is offered if nobody watched the
  run: memory is looked at every 2 seconds, and only while the window, the icon or a waiting `run` is there. Shorter peaks can be missed.
- **Does it fit now?** Follows the memory while the window is open. It uses the queue's own rule: the limit plus a reserve (the "nearly
  full" setting) must be available after all that running jobs may still take. It is about this moment, not a promise for later.
- **Add a step** makes a chain: the steps run one after another, and if one fails, goes over its limit or is stopped, the later ones do not
  run. The list and History say so for each: "Not run because step 2 failed."

## Chains

- Every step is a job of its own, with the same limit, folder and cores. `cd` and variables do not carry over to the next step.
  A step counts as failed by its exit code; for several commands in one step (`a; b`) that is the last one's. At most 20 steps.
- Stopping a step ends the chain; steps before it are not touched. "Run it again" on a step runs it and all steps after it.
- Quit Load Guard in the middle: the running step carries on, the next one starts (or is reported as not run) when Load Guard is open again.
- Close the terminal of a `chain` in the middle: the running step is stopped and the rest is not run. With `-d` it all goes on while the window or the icon is there.
- After a restart of the computer: the step that ran is interrupted and the rest is not run. If it happened between two steps, the rest is on hold.
- Docker: a container in the background (`docker run -d`) belongs to its step, but does not say whether it failed. Leave out `-d` in a chain.

## How early it warns

Measured with made-up readings from 5.3 GB available: 49 s ahead for a leak of 100 MB a second, 14 s at 300, 2 s at 1 GB a second.
A program that loads several GB over some seconds looks the same as a leak at first, so a warning may come and pass.
**A program that takes 2 GB a second is faster than the warning.** Only a job's limit protects against that.

When memory is nearly full, running jobs are paused and go on when there is room for all they may still take. If you let one go on by
hand, it is left alone until the shortage is over. Its limit still holds.

## Terminal

    ./run.sh run --mem 6G --cores 2 -- python train.py     waits its turn, shows the output, passes on the exit code
    ./run.sh run -d --mem 4G "make && make test"           queue it and return
    ./run.sh run --mem last -- python train.py             the limit from its last run, with some room
    ./run.sh chain --mem 4G "make" "make test" "./pack.sh" in order; stops at the first that fails and passes on its exit code
    ./run.sh list | log ID | pause ID | resume ID | stop ID | start ID | again ID | status

- Without `--mem` a job gets the usual limit from the settings, and `run` says what the last run used.
- A job that needs more than its limit is ended (exit code 137); the rest of the computer carries on.
- `docker run` gets the same limit, also in loops and in scripts the job calls. Your own `-m` or `--cpus` stay as you wrote them.
  Not limited: `docker build`, `compose` and `exec` (the job's output says so), `docker start` of a container made earlier,
  and docker called with `sudo` or by its full path.
- A container started with `docker run -d` still counts as the job until it ends.
- Jobs get no keyboard input.
- The newest 50 ended jobs are kept with what they wrote; older ones are deleted, a chain only as a whole. A job that is no longer in the
  list gives no suggestion either.
- Values of ordinary variables such as PATH are saved with a job. Others only with `--env NAME`.

## Tests

    python3 tests/test_core.py; python3 tests/test_jobs.py; python3 tests/test_monitor.py; python3 tests/test_docker.py; python3 tests/test_start.py; python3 tests/test_advice.py; python3 tests/test_chain.py      (they may run side by side)
    tests/look.sh /tmp/pictures        pictures of every page (image linux-app-tester)
    docker run --rm --init --memory 400m --network none -v "$PWD:/app:ro" linux-app-tester ui python3 /app/tests/desktop.py       (and window.py, newjob.py, freeze.py)

## Licence

MIT, see [LICENSE](LICENSE).
