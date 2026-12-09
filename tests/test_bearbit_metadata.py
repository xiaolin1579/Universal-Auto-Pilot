import unittest
from unittest.mock import patch

from auto_upload import UploadBlocked
from upload_sites import bearbit_metadata

URL = 'https://bearbit.org/details.php?id=1'


def page(description, screenshot=None):
    rows = ''.join(
        f'<tr><td>{label}</td><td>{value}</td></tr>'
        for label, value in (
            ('Category', 'Movies'),
            ('Description', description),
            (('Screenshot', screenshot) if screenshot is not None else ('Report', '-')),
        ))
    return ('<html><body><a href="https://bearbit.org/logout.php">logout</a>'
            f'<h1>Source title</h1><table>{rows}</table></body></html>')


class BearBitMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_screenshot_row_image_is_appended_when_description_has_none(self):
        html = page('Plain text only', '<a href="https://i.example/img.jpg">img</a>')
        with patch('image_rehost.resolve_image_page_url', return_value='https://i.example/img.jpg'):
            metadata = await bearbit_metadata(html, URL)
        self.assertIn('[img]https://i.example/img.jpg[/img]', metadata['description'])
        self.assertEqual(metadata['picture'], 'https://i.example/img.jpg')

    async def test_screenshot_already_in_description_is_not_added_twice(self):
        html = page('[img]https://i.example/img.jpg[/img]',
                    '<a href="https://host.example/page">img</a>')
        with patch('image_rehost.resolve_image_page_url', return_value='https://i.example/img.jpg'):
            metadata = await bearbit_metadata(html, URL)
        self.assertEqual(metadata['description'].count('https://i.example/img.jpg'), 1)

    async def test_screenshot_page_link_is_resolved_to_the_direct_image(self):
        html = page('Text', '<a href="https://imgbb.ws/abc">img</a>')
        with patch('image_rehost.resolve_image_page_url',
                   return_value='https://s1.imgbb.ws/file/storage-sv1/abc.jpg') as resolve:
            metadata = await bearbit_metadata(html, URL)
        resolve.assert_called_once_with('https://imgbb.ws/abc')
        self.assertIn('[img]https://s1.imgbb.ws/file/storage-sv1/abc.jpg[/img]', metadata['description'])
        self.assertEqual(metadata['picture'], 'https://s1.imgbb.ws/file/storage-sv1/abc.jpg')

    async def test_unresolvable_screenshot_keeps_the_description_intact(self):
        html = page('Text', '<a href="https://imgbb.ws/abc">img</a>')
        with patch('image_rehost.resolve_image_page_url', return_value=None):
            metadata = await bearbit_metadata(html, URL)
        self.assertEqual(metadata['description'], 'Text')
        self.assertEqual(metadata['picture'], '')

    async def test_description_still_requires_source_content(self):
        with self.assertRaisesRegex(UploadBlocked, 'description is empty'):
            await bearbit_metadata(page('', '<a href="https://i.example/img.jpg">img</a>'), URL)


if __name__ == '__main__':
    unittest.main()
