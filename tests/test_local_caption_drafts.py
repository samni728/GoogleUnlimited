"""Upstream-local-only caption planner and durable human review (no Google API)."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from webui.photo_captions import CaptionPathError, description_from_folder
from webui.caption_tags import folder_keywords, description_with_keywords
from webui.caption_drafts import DraftError, initialize, prepare, preview, approve


class CaptionPureHelpers(unittest.TestCase):
    def test_hierarchy_and_literal_date_without_filename_or_exif(self):
        root = Path('/nonexistent/Photos/1、旅行相册')
        path = root/'2.湖边旅行'/'2021年6月家庭聚会'/'IMG_0001.JPG'
        result = description_from_folder(root,path)
        self.assertEqual(result,'旅行相册｜湖边旅行｜2021年6月家庭聚会')
        self.assertNotIn('IMG_0001',result)
        self.assertIn('2021年6月',folder_keywords(result))
        self.assertTrue(description_with_keywords(result,['家庭聚会']).endswith('关键词：家庭聚会'))

    def test_camera_and_backup_folders_are_ignored(self):
        root = Path('/nonexistent/Photos/Family')
        self.assertEqual(description_from_folder(root,root/'DCIM'/'100APPLE'/'Spring'/'a.JPG'),
                         'Family｜Spring')

    def test_outside_and_symlink_escape_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'photos';root.mkdir()
            outside=Path(tmp)/'other';outside.mkdir()
            (root/'escape').symlink_to(outside,target_is_directory=True)
            for path in (outside/'bad.JPG',root/'escape'/'bad.JPG',root/'..'/'other'/'bad.JPG'):
                with self.assertRaises(CaptionPathError):
                    description_from_folder(root,path)

    def test_only_declaration_of_single_file_allowed(self):
        self.assertEqual(description_from_folder('/photos/one.JPG', '/photos/one.JPG',source_kind='file'),'photos')
        with self.assertRaises(CaptionPathError):
            description_from_folder('/photos/one.JPG', '/photos/two.JPG',source_kind='file')


class LocalDraftLedger(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'Pictures';self.root.mkdir()
        self.media=self.root/'Holiday'/'2020年9月日落'/'x.JPG'
        self.media.parent.mkdir(parents=True)
        self.media.write_bytes(b'not a real image; immutable fixture')
        self.original=self.media.read_bytes()
        self.dbpath=Path(self.tmp.name)/'drafts.sqlite3'
        self.db=sqlite3.connect(self.dbpath)
        self.addCleanup(self.db.close)
        initialize(self.db)

    def test_opt_in_prepare_preview_and_approve_persist_without_media_change(self):
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM local_caption_drafts').fetchone()[0],0)
        with self.db:
            counts=prepare(self.db,7,str(self.root),[(11,str(self.media))])
        self.assertEqual(counts['created'],1)
        self.assertFalse(counts['cloud_written'])
        suggestion=preview(self.db,7)['examples'][0]
        self.assertEqual(suggestion['status'],'draft')
        self.assertIn('日落',suggestion['suggestion'])
        candidates=suggestion['folder_keywords']
        with self.db:
            result=approve(self.db,7,11,[candidates[-1]],expected_draft=suggestion['draft'])
        self.assertEqual(result['status'],'approved')
        self.assertFalse(result['cloud_written'])
        self.assertEqual(preview(self.db,7)['examples'][0]['status'],'approved')
        self.assertEqual(prepare(self.db,7,str(self.root),[(11,str(self.media))])['preserved_approved'],1)
        self.assertEqual(self.media.read_bytes(),self.original)
        with sqlite3.connect(self.dbpath) as reopened:
            self.assertEqual(preview(reopened,7)['examples'][0]['status'],'approved')

    def test_reject_stale_unknown_keywords_and_other_source(self):
        with self.db:
            prepare(self.db,9,str(self.root),[(1,str(self.media))])
        e=preview(self.db,9)['examples'][0]
        for tags, expected in [(['虚构地点'],e['draft']), ([], 'stale draft')]:
            with self.assertRaises(DraftError):
                approve(self.db,9,1,tags,expected_draft=expected)
        with self.assertRaises(DraftError):
            approve(self.db,10,1,[],expected_draft=e['draft'])
        self.assertEqual(preview(self.db,9)['examples'][0]['status'],'draft')

    def test_reject_any_invalid_path_before_writing(self):
        outside=Path(self.tmp.name)/'outside.JPG'
        with self.assertRaises(DraftError):
            prepare(self.db,9,str(self.root),[(1,str(self.media)),(2,str(outside))])
        self.assertEqual(preview(self.db,9)['examples'],[])
        with self.assertRaises(DraftError):
            prepare(self.db,9,str(self.root),[(1,str(self.media)),(1,str(self.media))])

    def test_refresh_only_unreviewed_and_source_isolation(self):
        p2=self.root/'Festival'/'y.JPG';p2.parent.mkdir();p2.write_bytes(b'test')
        with self.db:
            prepare(self.db,1,str(self.root),[(10,str(self.media)),(11,str(p2))])
            prepare(self.db,2,str(self.root),[(20,str(p2))])
            first=preview(self.db,1)['examples'][0]
            approve(self.db,1,10,[],expected_draft=first['draft'])
            self.db.execute("UPDATE local_caption_drafts SET base_text='stale' WHERE source_id=1 AND job_id=11")
            result=prepare(self.db,1,str(self.root),[(10,str(self.media)),(11,str(p2))])
        self.assertEqual(result['refreshed'],1)
        self.assertEqual(result['preserved_approved'],1)
        self.assertEqual(preview(self.db,2)['examples'][0]['job_id'],20)
        self.assertTrue(all(x['status']=='draft' for x in preview(self.db,2)['examples']))

    def test_limit_and_id_rejections(self):
        for bad in (0,-1,True,'4'):
            with self.assertRaises(DraftError):
                preview(self.db,bad)
        with self.assertRaises(DraftError):
            preview(self.db,1,limit=201)


if __name__=='__main__': unittest.main()
