import json
from pathlib import Path
import sys
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.branding import make_logo_svg as logo


def test_main_artboard_filter_color_and_missing_paths(tmp_path):
    def node(x, color=None):
        return {'kind': {'type': 'path', 'path': {'subpaths': [{'anchors': [{'p': [x, 0]}, {'p': [x + 2, 2]}]}]}},
                'appearance': {'items': [] if color is None else [{'kind': 'fill', 'paint': {'type': 'solid', 'color': color}}]}}
    doc = {'layers': [{'name': 'Text', 'kind': {'children': [node(0), {'kind': {'type': 'group'}}, node(20, {'r': 1, 'g': 0, 'b': 0})]}}],
           'artboards': [{'rect': {'x0': -1, 'y0': -1, 'x1': 5, 'y1': 5}}, {'rect': {'x0': 19, 'y0': -1, 'x1': 25, 'y1': 5}}]}
    src, dst = tmp_path / 'source.json', tmp_path / 'out.svg'
    src.write_text(json.dumps({'document': doc}))
    logo.main(str(src), str(dst))
    assert 'fill="#ff0000"' in dst.read_text() and 'currentColor' not in dst.read_text()
    logo.main(str(src), str(dst), '1')
    assert 'fill="currentColor"' in dst.read_text() and '#ff0000' not in dst.read_text()
    doc['layers'][0]['kind']['children'] = []
    src.write_text(json.dumps({'document': doc}))
    with pytest.raises(SystemExit, match='has no paths'):
        logo.main(str(src), str(dst))
