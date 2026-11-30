import os
import tempfile
import unittest
from pathlib import Path
import maya_project_relinker as m

HEADER = b'//Maya ASCII 2025 scene\n'

class RelinkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old = str(self.root / 'old')
        self.new = str(self.root / 'new')
        Path(self.new).mkdir()
    def write(self, name, data):
        p = Path(self.new)/name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p
    def scene(self, name, text):
        return self.write(name, HEADER + text.encode())
    def test_windows_to_posix(self):
        self.assertEqual(m.remap(br'C:\\Project\\scenes\\rig.ma','c:/project',self.new), (self.new+'/scenes/rig.ma').encode())
    def test_mac_external_to_windows(self):
        self.assertEqual(m.remap(b'/Volumes/Studio SSD/Film/scenes/rig.ma','/Volumes/Studio SSD/Film','E:/Film'),b'E:/Film/scenes/rig.ma')
    def test_windows_drive_letter_change(self):
        self.assertEqual(m.remap(br'E:\Film\cache\shot.abc','e:/film','F:/Film'),b'F:/Film/cache/shot.abc')
    def test_windows_to_mac_external(self):
        self.assertEqual(m.remap(br'E:\Film\sourceimages\a.<UDIM>.exr','E:/Film','/Volumes/Studio SSD/Film'),b'/Volumes/Studio SSD/Film/sourceimages/a.<UDIM>.exr')
    def test_offline_source_and_external_project_scan(self):
        old='/Volumes/Offline SSD/Film'
        self.assertEqual(m.validate_roots(old,self.new),(old,self.new))
        self.scene('rig.ma','')
        f=self.scene('shot.ma',f'file -r "{old}/rig.ma";')
        self.assertEqual(len(m.scan_one(str(f),old,self.new)['edits']),1)
    def test_unc(self):
        self.assertEqual(m.remap(br'\\\\server\\share\\project\\rig.ma','//SERVER/share/project',self.new), (self.new+'/rig.ma').encode())
    def test_boundary_case_relative_and_traversal(self):
        for p in [self.old+'2/a.ma',self.old.upper()+'/a.ma','scenes/a.ma',self.old+'/../a.ma']:
            self.assertIsNone(m.remap(p.encode(),self.old,self.new))
    def test_same_nested_and_relative_roots(self):
        for old,new in [(self.new,self.new),(self.new,self.new+'/child'),('relative',self.new)]:
            with self.assertRaises(ValueError): m.validate_roots(old,new)
    def test_references_preview_backup_and_idempotence(self):
        self.scene('rig.ma','')
        f=self.scene('shot.ma',f'file -r -ns "rig"\n -rfn "rigRN" "{self.old}/rig.ma";\nfile -r "{self.old}/missing.ma";\n')
        original=f.read_bytes()
        plan=m.scan_project(self.old,self.new)
        rec=next(r for r in plan['records'] if r['path']==str(f))
        self.assertEqual(len(rec['edits']),1)
        self.assertEqual(f.read_bytes(),original)
        backup=m.patch_one(rec)
        self.assertEqual(Path(backup).read_bytes(),original)
        self.assertIn((self.new+'/rig.ma').encode(),f.read_bytes())
        self.assertIn((self.old+'/missing.ma').encode(),f.read_bytes())
        self.assertEqual(len(m.scan_one(str(f),self.old,self.new)['edits']),0)
    def test_comments_and_quoted_embedded_commands(self):
        self.scene('rig.ma','')
        f=self.scene('shot.ma',f'// file -r "{self.old}/rig.ma";\n/* file -r "{self.old}/rig.ma"; */\ncreateNode script -n "s";\nsetAttr ".b" -type "string" "text; file -r \\"{self.old}/rig.ma\\";";\nfile -r "{self.old}/rig.ma";\n')
        self.assertEqual(len(m.scan_one(str(f),self.old,self.new)['edits']),1)
    def test_texture_local_only_and_udim(self):
        self.write('tex/a.1001.png',b'texture')
        f=self.scene('asset.ma',f'createNode file -n "f";\nsetAttr ".ftn" -type "string" "{self.old}/tex/a.<UDIM>.png";\nselect -ne :defaultTextureList1;\nsetAttr "other.ftn" -type "string" "{self.old}/tex/a.<UDIM>.png";\n')
        rec=m.scan_texture_one(str(f),self.old,self.new)
        self.assertEqual(len(rec['edits']),1)
        m.patch_one(rec)
        self.assertIn((self.new+'/tex/a.<UDIM>.png').encode(),f.read_bytes())
    def test_arnold_and_image_plane(self):
        self.write('a.png',b'x')
        f=self.scene('a.ma',f'createNode aiImage -n "a";\nsetAttr ".filename" -type "string" "{self.old}/a.png";\ncreateNode imagePlane -n "p";\nsetAttr ".imn" -type "string" "{self.old}/a.png";\n')
        self.assertEqual(len(m.scan_texture_one(str(f),self.old,self.new)['edits']),2)
    def test_alembic_layers_and_empty(self):
        self.write('base.abc',b'abc'); self.write('layer.abc',b'abc'); self.write('empty.abc',b'')
        f=self.scene('light.ma',f'createNode AlembicNode -n "cache";\nsetAttr ".fn" -type "string" "{self.old}/base.abc";\nsetAttr ".fns" -type "stringArray" 2 "{self.old}/layer.abc" "{self.old}/empty.abc";\n')
        rec=m.scan_alembic_one(str(f),self.old,self.new)
        self.assertEqual(len(rec['edits']),2)
        m.patch_one(rec)
        self.assertIn((self.old+'/empty.abc').encode(),f.read_bytes())
    def test_stale_hash(self):
        self.scene('rig.ma','')
        f=self.scene('s.ma',f'file -r "{self.old}/rig.ma";')
        rec=m.scan_one(str(f),self.old,self.new)
        f.write_bytes(f.read_bytes()+b'\n//changed')
        with self.assertRaises(RuntimeError): m.patch_one(rec)
    def test_invalid_and_binary(self):
        self.write('invalid.ma',b'not maya'); self.write('._hidden.ma',HEADER); self.write('binary.mb',b'fake')
        p=m.scan_project(self.old,self.new)
        self.assertEqual(len(p['invalid']),1); self.assertEqual(p['metadata'],1); self.assertEqual(p['scanned'],1)
    def test_nested_reference_blocker(self):
        f=self.scene('rig.ma',f'file -r "{self.old}/model.ma";')
        bad,notes=m.validate_nested(str(f),self.old,self.new)
        self.assertTrue(bad)
    def test_symlink_skipped(self):
        if not hasattr(os,'symlink'): self.skipTest('no symlink')
        target=self.root/'outside.ma'; target.write_bytes(HEADER)
        try: os.symlink(target,Path(self.new)/'linked.ma')
        except OSError: self.skipTest('symlink unavailable')
        p=m.scan_project(self.old,self.new)
        self.assertEqual(len(p['records']),0); self.assertEqual(len(p['unreadable']),1)

if __name__=='__main__': unittest.main()
