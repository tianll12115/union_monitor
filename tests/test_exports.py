import json
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from contextlib import closing
from functools import partial
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from serve import Handler

class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.server=ThreadingHTTPServer(('127.0.0.1',0),partial(Handler,directory=self.tmp.name))
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.origin=f'http://127.0.0.1:{self.server.server_port}'
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.tmp.cleanup()
    def post(self,name,origin=None):
        return urllib.request.urlopen(urllib.request.Request(self.origin+'/api/export',data=json.dumps({'name':name,'csv':'\ufeff"PR","标题"\r\n"1","测试"'}).encode(),headers={'Content-Type':'application/json','Origin':origin or self.origin}),timeout=5)
    def post_sidecar(self,name,content):
        return urllib.request.urlopen(urllib.request.Request(self.origin+'/api/export',data=json.dumps({'name':name,'content':content,'kind':'sidecar'}).encode(),headers={'Content-Type':'application/json','Origin':self.origin}),timeout=5)
    def test_dashboard_and_export_reuse_the_same_local_connection(self):
        (Path(self.tmp.name) / 'index.html').write_bytes(b'<h1>Dashboard</h1>')
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)) as connection:
            connection.request('GET', '/index.html')
            page = connection.getresponse()
            self.assertEqual(page.version, 11)
            self.assertEqual(page.read(), b'<h1>Dashboard</h1>')
            self.assertEqual(page.headers['Cache-Control'], 'no-store')
            socket = connection.sock
            self.assertIsNotNone(socket)

            content = '\ufeff"PR"\r\n"1"'
            connection.request('POST', '/api/export', json.dumps({'name': 'result.csv', 'csv': content}),
                               {'Content-Type': 'application/json', 'Origin': self.origin})
            export = connection.getresponse()
            self.assertEqual(export.status, 201)
            destination = json.load(export)['url']
            self.assertIs(connection.sock, socket)

            connection.request('GET', destination)
            download = connection.getresponse()
            self.assertEqual(download.status, 200)
            self.assertEqual(download.read(), content.encode('utf-8'))
            self.assertIn('attachment', download.headers['Content-Disposition'])
            self.assertIs(connection.sock, socket)

    def test_csv_export_is_saved_and_readable(self):
        try:
            with self.post('ubs-engine-pr-summary.csv') as r:d=json.load(r)
        except urllib.error.HTTPError as e:
            code=e.code;e.close();self.fail(f'CSV export unavailable: HTTP {code}')
        raw=(Path(self.tmp.name)/d['url'].lstrip('/')).read_text('utf-8-sig')
        self.assertIn('"1","测试"',raw)
        with urllib.request.urlopen(self.origin+d['url']) as r:self.assertEqual(r.status,200)
    def test_versioned_sidecar_is_saved_next_to_the_csv(self):
        with self.post_sidecar('ubs-engine-pr-summary.export.json','{"report_version":"ubs-export-report-v1","duration_unit":"ms"}') as r:d=json.load(r)
        raw=(Path(self.tmp.name)/d['url'].lstrip('/')).read_text('utf-8')
        self.assertEqual(json.loads(raw)['report_version'],'ubs-export-report-v1')
        self.assertEqual(json.loads(raw)['duration_unit'],'ms')
        with urllib.request.urlopen(self.origin+d['url']) as r:
            self.assertEqual(r.status,200)
            self.assertIn('attachment',r.headers.get('Content-Disposition',''))
    def test_sidecar_rejects_bad_extension(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:self.post_sidecar('../x.json','{}')
        self.assertEqual(caught.exception.code,400);caught.exception.close()
    def test_path_traversal_and_external_origin_rejected(self):
        for name,origin in [('../outside.csv',None),('test.csv','https://example.com')]:
            with self.assertRaises(urllib.error.HTTPError) as caught:self.post(name,origin)
            self.assertIn(caught.exception.code,[400,403])
            caught.exception.close()

if __name__=='__main__':unittest.main()
