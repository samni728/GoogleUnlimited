"""End-to-end isolated HTTP and read-only duplicate review with synthetic images."""
import hashlib
import http.client
import json
import sqlite3
import struct
import tempfile
import threading
import unittest
import zlib
from pathlib import Path

from webui.server import Store,UserError,make_handler,ThreadingHTTPServer
from webui.review_thumbnail import create_thumbnail,PreviewUnavailable


def tiny_png():
    def chunk(name,data):
        return struct.pack('!I',len(data))+name+data+struct.pack('!I',zlib.crc32(name+data)&0xffffffff)
    return (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',1,1,8,2,0,0,0))+
            chunk(b'IDAT',zlib.compress(b'\0\xff\x00\x00'))+chunk(b'IEND',b''))


class VisualDuplicateTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'images';self.root.mkdir()
        content=tiny_png()
        self.files=[self.root/'A'/'a.png',self.root/'B'/'b.png']
        for file in self.files:
            file.parent.mkdir();file.write_bytes(content)
        self.store=Store(Path(self.tmp.name)/'isolated-state',worker=False)
        self.addCleanup(self.store.close)
        with self.store.connection() as con:
            con.execute('''INSERT INTO sources(path,kind,enabled,upload_ready,added_at)
                VALUES (?,'directory',1,0,'fixture')''',(str(self.root),))
            sid=con.execute('SELECT id FROM sources').fetchone()[0]
            digest=hashlib.sha256(content).hexdigest()
            for path in self.files:
                con.execute('''INSERT INTO jobs(path,name,source_id,bytes,digest,status,
                    media_kind,updated_at) VALUES (?,?,?,?,?,'pending_review','image','fixture')''',
                    (str(path),path.name,sid,path.stat().st_size,digest))
        self.digest=digest
        self.ids=[j['id'] for j in self.store.jobs()]

    def test_real_sips_preview_unchanged_and_source_confinement(self):
        before={str(f):f.read_bytes() for f in self.files}
        result=create_thumbnail(str(self.files[0]),str(self.root))
        self.assertTrue(result.startswith(b'\xff\xd8\xff'))
        self.assertLess(len(result),2*1024*1024)
        self.assertEqual(before,{str(f):f.read_bytes() for f in self.files})
        outside=Path(self.tmp.name)/'outside.png';outside.write_bytes(tiny_png())
        with self.assertRaises(PreviewUnavailable):
            create_thumbnail(str(outside),str(self.root))
        (self.root/'escape.png').symlink_to(outside)
        with self.assertRaises(PreviewUnavailable):
            create_thumbnail(str(self.root/'escape.png'),str(self.root))

    def test_group_members_and_visibility_no_business_mutations(self):
        groups=self.store.duplicate_review_groups()
        self.assertEqual(groups['total'],1)
        self.assertTrue(groups['read_only'])
        members=self.store.duplicate_review_members(self.digest)
        self.assertEqual(members['total'],2)
        self.assertEqual(len(self.store.duplicate_review_thumbnail(self.ids[0]))>0,True)
        with self.assertRaises(UserError):
            self.store.duplicate_review_members('../bad')
        with self.store.connection() as con:
            con.execute("UPDATE jobs SET status='queued' WHERE id=?",(self.ids[0],))
        with self.assertRaises(UserError):
            self.store.duplicate_review_thumbnail(self.ids[0])
        self.assertEqual(self.store.duplicate_review_groups()['total'],0)

    def test_http_ui_and_binary_thumbnail(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(self.store))
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=12)
        self.addCleanup(conn.close)
        def get(url):
            conn.request('GET',url)
            resp=conn.getresponse();return resp.status,resp.getheader('Content-Type'),resp.read()
        status,_,page=get('/review.html')
        self.assertEqual(status,200);self.assertIn('只读审核'.encode(),page)
        status,_,js=get('/review.js')
        self.assertEqual(status,200);self.assertIn(b'const selections = new Map()',js)
        status,_,groups=get('/api/duplicate-review/groups')
        self.assertEqual(status,200);self.assertEqual(json.loads(groups)['total'],1)
        status,_,image=get('/api/duplicate-review/thumbnail?job_id='+str(self.ids[0]))
        self.assertEqual(status,200);self.assertTrue(image.startswith(b'\xff\xd8\xff'))
        status,_,_=get('/api/duplicate-review/thumbnail?job_id=9999999')
        self.assertEqual(status,404)
        status,_,_=get('/api/duplicate-review/members?digest=not-a-digest')
        self.assertEqual(status,400)


if __name__=='__main__':unittest.main()
