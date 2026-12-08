"""HTTP smoke: the optional six-stage workbench is purely additive and read-only."""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from webui.server import Store,make_handler,ThreadingHTTPServer

class WorkflowHTTP(unittest.TestCase):
    def test_workbench_assets_and_readonly_status(self):
        with tempfile.TemporaryDirectory() as temp:
            store=Store(Path(temp)/'offline',worker=False)
            server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(store))
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=8)
                def get(path):
                    conn.request('GET',path)
                    response=conn.getresponse()
                    return response.status,response.read()
                before=store.jobs_total()
                s,html=get('/index.html')
                self.assertEqual(s,200)
                self.assertIn(b'/source-workflow.js',html)
                self.assertIn(b'gu-source-flow-stages',html)
                s,js=get('/source-workflow.js')
                self.assertEqual(s,200)
                self.assertIn(b'function stages(source,status={})',js)
                self.assertNotIn(b'caption_runner',js)
                self.assertNotIn(b'caption_outbox',js)
                s,css=get('/source-workflow.css')
                self.assertEqual(s,200)
                self.assertIn(b'gu-flow-card',css)
                s,raw=get('/api/status')
                self.assertEqual(s,200)
                self.assertFalse(json.loads(raw)['upload_enabled'])
                self.assertEqual(store.jobs_total(),before)
            finally:
                server.shutdown();server.server_close();store.close()

if __name__=='__main__':unittest.main()
