"""Image bytes are not successful text reads or edit authorizations."""
import asyncio

import pytest
from agents import tools


@pytest.mark.parametrize("content,media_type", [
    (b'\x89PNG\r\n\x1a\n' + b'\0binary-image-data' * 100, 'image/png'),
    (b'\xff\xd8\xff\xe0' + b'\0binary-image-data' * 100, 'image/jpeg'),
], ids=['png', 'jpeg'])
def test_image_read_is_bounded_failure_and_does_not_mark_file_read(tmp_path, content, media_type):
    path = tmp_path / 'attachment.dat'
    path.write_bytes(content)
    state = {}
    result = asyncio.run(tools.execute_tool('read_file', {'file_path': str(path)}, state))
    assert result.status == tools.TOOL_FAILED
    assert result.error_code == 'binary-file'
    assert result.metadata['media_type'] == media_type
    assert len(str(result)) < 500
    assert not result.artifact_paths
    assert state == {}
    assert path.read_bytes() == content


@pytest.mark.parametrize('encoding', ['utf-8', 'gbk'])
def test_text_with_image_extension_still_reads_by_content(tmp_path, encoding):
    path = tmp_path / 'notes.png'
    path.write_bytes('正常文本，不是图片。'.encode(encoding))
    result = tools._read_file({'file_path': str(path)})
    assert result.ok and '正常文本，不是图片。' in result


def test_text_control_characters_are_not_a_binary_heuristic(tmp_path):
    path = tmp_path / 'control.txt'
    path.write_bytes(b'A\0B\nC')
    result = tools._read_file({'file_path': str(path)})
    assert result.ok and 'A\0B' in result
