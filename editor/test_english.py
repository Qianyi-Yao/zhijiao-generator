"""Regression checks for the shared Chinese/English publishing pipeline."""
import json
from pathlib import Path
import tempfile
import unittest
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from server import EditorError, LibraryEditorStore, atomic_write, json_bytes, handler_for


class EnglishLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'characters.js').write_text('cardId: 1, name: "测试人物"', encoding='utf-8')
        for folder in ('library', 'library-en'):
            atomic_write(self.root / folder / 'data/library.json', json_bytes({'articles': []}))
        self.en = LibraryEditorStore(self.root, 'en')
        self.zh = LibraryEditorStore(self.root)

    def draft(self, store, number=1, source='main'):
        return store.save_draft({
            'id': f'{number:032x}', 'title': f'Entry {number}', 'date_start': '2026-12-03',
            'source': source, 'characters': ['Gwen John'], 'has_errors': True,
            'doc': {'type': 'doc', 'content': [{'type': 'paragraph', 'content': [
                {'type': 'text', 'text': 'A personal reading note.'}]}]}, 'published_hash': None})

    def publish(self, store, draft):
        return store.publish(draft['id'], store.library()[1])

    def test_separate_libraries_and_single_day(self):
        self.publish(self.en, self.draft(self.en))
        self.publish(self.zh, self.draft(self.zh))
        english = self.en.library()[0]['articles'][0]
        chinese = self.zh.library()[0]['articles'][0]
        self.assertEqual(english['date_end'], '2026-12-03')
        self.assertEqual(chinese['date_end'], '2026-12-09')
        self.assertIn('episode', chinese)
        self.assertNotIn('episode', english)
        self.assertNotEqual(self.en.drafts, self.zh.drafts)

    def test_republish_preserves_id_and_publication_time(self):
        draft = self.draft(self.en)
        result = self.publish(self.en, draft)
        original = self.en.library()[0]['articles'][0]
        draft = self.en.get_draft(draft['id'])
        draft['title'] = 'Revised essay'
        draft['source'] = 'extra'
        draft['has_errors'] = False
        self.en.save_draft(draft)
        self.assertEqual(self.publish(self.en, draft)['articleId'], result['articleId'])
        revised = self.en.library()[0]['articles'][0]
        self.assertEqual(revised['published_at'], original['published_at'])
        self.assertEqual(revised['source'], 'extra')
        self.assertFalse(revised['has_errors'])
        self.assertEqual(len(self.en.library()[0]['articles']), 1)

    def test_external_changes_and_stale_draft_are_rejected(self):
        draft = self.draft(self.en)
        self.publish(self.en, draft)
        with self.assertRaises(EditorError):
            self.en.save_draft(draft)
        library, old_hash = self.en.library()
        library['articles'][0]['title'] = 'External edit'
        atomic_write(self.en.data, json_bytes(library))
        with self.assertRaises(EditorError):
            self.en.publish(draft['id'], old_hash)
        with self.assertRaises(EditorError):
            self.publish(self.en, draft)

    def test_failed_draft_commit_rolls_back_library(self):
        draft = self.draft(self.en)
        before = self.en.data.read_bytes()
        original_write = atomic_write

        def fail_draft(path, data):
            if path == self.en.draft_path(draft['id']):
                raise OSError('simulated write failure')
            return original_write(path, data)

        with patch('server.atomic_write', side_effect=fail_draft):
            with self.assertRaises(OSError):
                self.publish(self.en, draft)
        self.assertEqual(self.en.data.read_bytes(), before)
        self.assertIsNone(self.en.get_draft(draft['id'])['published_hash'])

    def test_legacy_id_and_sample_import_are_stable(self):
        sample = self.draft(self.en)
        sample['legacy_id'] = 'impressionism'
        atomic_write(self.en.draft_path(sample['id']), json_bytes(sample))
        self.assertEqual(self.publish(self.en, sample)['articleId'], 'impressionism')
        unpublished = self.draft(self.en, 2)
        atomic_write(self.root / 'library-en/sample-drafts.json', json_bytes([unpublished]))
        LibraryEditorStore(self.root, 'en')
        self.en.delete_draft(unpublished['id'])
        LibraryEditorStore(self.root, 'en')
        self.assertFalse(self.en.draft_path(unpublished['id']).exists())

    def test_english_images_fonts_and_link_validation(self):
        draft = self.draft(self.en)
        import base64
        image = self.en.save_image(draft['id'], base64.b64encode(b'\x89PNG\r\n\x1a\nfixture').decode())
        self.assertIn('/draft-assets/en/', image['src'])
        draft['doc']['content'].append({'type': 'image', 'attrs': {'src': image['src'], 'numbered': True, 'caption': 'Example'}})
        text = draft['doc']['content'][0]['content'][0]
        text['marks'] = [{'type': 'textStyle', 'attrs': {'fontFamily': 'Literata Regular'}}]
        self.en.save_draft(draft)
        self.publish(self.en, draft)
        blocks = self.en.library()[0]['articles'][0]['paragraphs']
        self.assertEqual(blocks[0]['runs'][0]['font'], 'Literata Regular')
        self.assertTrue((self.en.images.parent / blocks[1]['images'][0]).is_file())
        draft = self.en.get_draft(draft['id'])
        text = draft['doc']['content'][0]['content'][0]
        text['marks'].append({'type': 'link', 'attrs': {'href': '#article=missing'}})
        self.en.save_draft(draft)
        with self.assertRaises(EditorError):
            self.publish(self.en, draft)

    def test_http_target_selection_and_image_serving(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.zh, 'test-token'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_port}'

            def request(route, body=None):
                headers = {'Content-Type': 'application/json', 'X-Editor-Token': 'test-token'}
                req = urllib.request.Request(base + route, data=json_bytes(body) if body else None, headers=headers)
                with urllib.request.urlopen(req) as response:
                    return json.load(response)

            draft = self.draft(self.en)
            draft['title'] = 'Saved over HTTP'
            saved = request('/api/draft?library=en', draft)
            state = request('/api/state?library=en')
            self.assertEqual(state['drafts'][0]['title'], saved['title'])
            self.assertEqual(request('/api/state')['drafts'], [])
            request('/api/publish?library=en', {'id': saved['id'], 'libraryHash': state['libraryHash']})
            self.assertEqual(len(request('/api/state?library=en')['articles']), 1)
            import base64
            raw = b'\x89PNG\r\n\x1a\nhttp fixture'
            image = request('/api/image?library=en', {'id': saved['id'], 'data': base64.b64encode(raw).decode()})
            with urllib.request.urlopen(base + image['src']) as response:
                self.assertEqual(response.read(), raw)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
