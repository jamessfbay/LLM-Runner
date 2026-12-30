import json
import sys
from pathlib import Path
import unittest
from uuid import uuid4
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"bench"))
from memory_rank import MemoryRanker, reader


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.k = str(uuid4())
        self.doc = dict(id=self.k,workspace_id=str(uuid4()),version=1,content="public test")
        self.read = Mock(return_value=[self.doc])
        self.rank = MemoryRanker("t",self.doc["workspace_id"],"a",self.read)
        self.run_engine = Mock(return_value=[[self.k]])

    def query(self):
        return self.rank.rank([self.k],["q"],"rev",self.run_engine)

    def test_always_reauthorize_hits_and_version_changes(self):
        self.assertEqual(self.query(),([[self.k]],1))
        self.assertEqual(self.query(),([[self.k]],0))
        self.assertEqual(self.read.call_count,4)
        self.doc["version"] += 1
        self.assertEqual(self.query(),([[self.k]],1))
        self.read.return_value=[]
        with self.assertRaises(PermissionError):
            self.query()
        self.read.return_value=[self.doc]
        self.assertEqual(self.query(),([[self.k]],1))

    def test_mutation_revocation_and_malformed_result(self):
        for item in ([],[dict(self.doc,version=2)],[dict(self.doc,workspace_id=str(uuid4()))]):
            self.read.side_effect = [[self.doc],item]
            with self.assertRaises(PermissionError):
                self.query()
        self.read.side_effect = None
        self.run_engine.return_value = [["other"]]
        with self.assertRaises(PermissionError):
            self.query()

    def test_reject_remote_plaintext(self):
        with self.assertRaises(ValueError):
            reader("http://example.com",lambda:"test")

    @patch("memory_rank.http.client.HTTPSConnection")
    def test_full_batch_read_contract_and_service_denial(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({"items":[self.doc]}).encode()
        read = reader("https://memshare.example",lambda:"fixture")
        self.assertEqual(read([self.k]),[self.doc])
        conn.request.assert_called_once_with("POST","/v1/memories/batch-read",
            json.dumps({"ids":[self.k]}),
            {"Content-Type":"application/json","Authorization":"Bearer fixture"})
        response.status = 403
        with self.assertRaises(PermissionError):
            read([self.k])
        self.assertEqual(conn.close.call_count,2)
