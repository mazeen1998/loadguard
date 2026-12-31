"""Started from a folder that holds files named like Python's own modules, the app must not run them."""
import os, pathlib, subprocess, tempfile, unittest
RUN = str(pathlib.Path(__file__).resolve().parent.parent / "run.sh")


class Start(unittest.TestCase):
    def test_files_in_the_current_folder_are_not_run(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("json", "gi", "argparse", "selectors", "select", "shlex", "zipfile", "gzip", "socket", "struct"):
                pathlib.Path(d, name + ".py").write_text(f"open({d!r} + '/RAN', 'a').write({name!r} + ' ')\n")
            env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "PYTHONPATH")}
            for extra in ({}, {"PYTHONPATH": d}):
                r = subprocess.run([RUN, "--help"], cwd=d, env={**env, **extra}, capture_output=True, text=True, timeout=30)
                self.assertFalse(os.path.exists(d + "/RAN"), os.path.exists(d + "/RAN") and open(d + "/RAN").read())
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("sage", r.stdout)


if __name__ == "__main__":
    unittest.main()
