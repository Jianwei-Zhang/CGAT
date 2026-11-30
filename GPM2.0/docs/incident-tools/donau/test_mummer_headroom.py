import runpy
import unittest
from pathlib import Path


class DonauHeadroomTests(unittest.TestCase):
    def test_private_donau_adapter_uses_hard_limit_and_current_node(self):
        adapter = Path(__file__).with_name("mummer-headroom")
        headroom = runpy.run_path(str(adapter))["headroom"]
        group = {"resAlloc": {"mem": 196608}, "resLimit": {"mem": 163840},
                 "nodeResUsages": [{"execNode": "arm", "memReal": 15312}]}
        job = {"state": "RUNNING", "jobId": "123", "taskExecNodes": "arm", "resGroups": [group]}
        self.assertEqual(headroom(job, "123", "arm"), (163840 - 15312) << 20)
        with self.assertRaises(ValueError):
            headroom(job, "123", "another-node")


if __name__ == "__main__":
    unittest.main()
