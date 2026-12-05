import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from cpr_archive import riff_chunks
from cpr_fields import read_attrs, walk
from cpr_new import main
from cubase_project import Project, read_archive, root_archives


UID = 'A0B1C2D3E4F567890123456789ABCDEF'
COMPONENT = b'new instrument state'
CONTROLLER = b'new controller state'


def preset_bytes():
    start = 48
    entries = (
        (b'Comp', start, len(COMPONENT)),
        (b'Cont', start + len(COMPONENT), len(CONTROLLER)),
    )
    data_end = start + len(COMPONENT) + len(CONTROLLER)
    return (struct.pack('<4sI32sQ', b'VST3', 1, UID.encode('ascii'), data_end)
            + COMPONENT + CONTROLLER + struct.pack('<4sI', b'List', len(entries))
            + b''.join(struct.pack('<4sqq', *entry) for entry in entries))


class NewProjectTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.output = self.root / 'project' / '新工程.cpr'

    def test_create_blank_project_without_any_input_files(self):
        self.assertEqual(main(['--out', str(self.output), '--sample-rate', '96000']), 0)
        data = self.output.read_bytes()
        chunks = riff_chunks(data)
        roots = root_archives(data, chunks)
        main_archive = read_archive(data, chunks, roots['Arrangement1'])
        self.assertFalse(any(node.name == 'MInstrumentTrackEvent' for node in main_archive.root.walk()))
        self.assertFalse(any(node.name == 'MAudioTrackEvent' for node in main_archive.root.walk()))
        node = read_archive(data, chunks, roots['Metadata']).root.get('StMedia::PAttributes')
        attrs, _ = read_attrs(data, node.data_start, node.end)
        rate = next(fields for _, _, fields in attrs[0].value if fields[0].value == b'AudioSampleRate\0')
        self.assertEqual(rate[3].value, 96000.0)

    def test_create_instruments_with_timeline_midi_and_independent_instances(self):
        (self.root / 'state.vstpreset').write_bytes(preset_bytes())
        manifest_path = self.root / 'instruments.json'
        spec = dict(name='Test VST3', preset='state.vstpreset', output_bus_channels=[2, 1], event_outputs=1)
        manifest_path.write_text(json.dumps([spec, spec]), encoding='utf-8')
        performance_path = self.root / 'performance.json'
        events = [
            dict(type='cc', beat=0, channel=0, controller=1, value=42),
            dict(type='note', beat=0.5, channel=0, pitch=60, velocity=78, duration=1, release_velocity=25),
            dict(type='program', beat=2, channel=2, program=5),
            dict(type='pitchbend', beat=2, channel=2, value=-1024),
        ]
        performance = dict(
            schema_version=2, kind='performance', title='Example', end_beats=8,
            tempo_map=[dict(beat=0, bpm=90, curve='step'), dict(beat=0.015, bpm=1000, curve='step'),
                       dict(beat=4, bpm=120, curve='linear')],
            meter_map=[dict(beat=0, numerator=4, denominator=4), dict(beat=4, numerator=3, denominator=4)],
            tracks=[dict(template_index=1, name='空片段', events=[]), dict(template_index=2, name='旋律', events=events)],
        )
        performance_path.write_text(json.dumps(performance), encoding='utf-8')
        self.assertEqual(main(['--out', str(self.output), '--performance', str(performance_path),
                               '--instruments', str(manifest_path)]), 0)
        data = self.output.read_bytes()
        project = Project(data)
        self.assertEqual([item['name'] for item in project.info], ['空片段', '旋律'])
        self.assertEqual(project.events, [[], events])
        self.assertEqual(project.meter_map, performance['meter_map'])
        self.assertEqual([point['curve'] for point in project.tempo_map], ['step', 'step', 'linear'])
        self.assertAlmostEqual(project.tempo_map[1]['beat'], 0.015, places=12)
        self.assertAlmostEqual(project.tempo_map[1]['bpm'], 1000, places=4)
        instance_ids = []
        for track in project.tracks:
            instrument = track.get('MInstrumentTrack')
            attrs, _ = read_attrs(data, instrument.data_start + 29, instrument.end)
            fields = dict(walk(attrs))
            prefix = ('Synth Slot', 'Plugin')
            self.assertEqual(fields[prefix + ('audioComponent',)].value, COMPONENT)
            self.assertEqual(fields[prefix + ('editController',)].value, CONTROLLER)
            self.assertEqual(fields[prefix + ('Active',)].value, 1)
            instance_ids.append(fields[prefix + ('IDString',)].value)
        self.assertEqual(len(set(instance_ids)), 2)

    def test_existing_output_is_preserved(self):
        self.output.parent.mkdir()
        self.output.write_bytes(b'existing project')
        with self.assertRaises(SystemExit):
            main(['--out', str(self.output)])
        self.assertEqual(self.output.read_bytes(), b'existing project')

    def test_invalid_ports_leave_no_output(self):
        with self.assertRaises(SystemExit):
            main(['--out', str(self.output), '--output-ports', 'O|driver', 'O|driver|right'])
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
