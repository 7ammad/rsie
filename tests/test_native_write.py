"""The observed native atomic-write seam with default Windows path limits."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import native


@unittest.skipUnless(os.name=='nt','Observed Win32 filesystem boundary')
class NativeWriteTests(unittest.TestCase):
    def test_observed_long_temp_write_is_atomic_and_cleans_failed_serialization(self):
        with tempfile.TemporaryDirectory(prefix='rsie-write-') as temporary:
            base=Path(temporary)/'project/agents/source-review/evidence/native'/('a'*32)
            parent=base/('t'*(238-len(str(base))-1));parent.mkdir(parents=True)
            path=parent/'delivery.json'
            self.assertEqual(len(str(path)),252)
            self.assertEqual(len(str(parent/('.native-'+'a'*32))),279)
            native.write(path,dict(task='isolated',status='captured'))
            before=path.read_bytes()
            self.assertEqual(json.loads(before),dict(task='isolated',status='captured'))
            with self.assertRaises(TypeError):native.write(path,dict(unsupported=object()))
            self.assertEqual(path.read_bytes(),before)
            self.assertEqual(list(parent.glob('.native-*')),[])
