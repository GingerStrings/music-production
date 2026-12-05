#!/usr/bin/env python3
"""Author a Cubase 15 RIF2 project from music data and optional local VST3 presets."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import math
from pathlib import Path
import struct
import sys
from uuid import uuid4

from cpr_archive import riff_chunks
from cpr_fields import Field, encode_attrs, pack_string, read_attrs, text_value, walk
from cpr_midi import PPQ, compare_events, encode_event
from cpr_new_devices import (
    MixerDevices, STEREO_OUT, STEREO_OUT_ID, STEREO_OUT_PATH,
    cstring, group, integer, number, text, ui_string,
)
from cpr_scaffold import root_id_table
from cpr_timeline import read_meter, read_tempo
from cubase_project import Project, read_archive, root_archives
from music_data import load_json, new_file, validate_performance
from music_timeline import TempoMap, validate_meters
from offline_render import split_vst3_preset


MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
CLASS_REFERENCE = 1 << 63
NULL_OBJECT = b'\0' * 8
BASE_CLASS = b'\xff' * 7 + b'\xfe'
OBJECT_CLASS = b'\xff' * 8


@dataclass(frozen=True)
class InstrumentPreset:
    name: str
    uid: str
    component: bytes
    controller: bytes
    output_bus_channels: tuple[int, ...]
    event_outputs: int


def read_presets(path):
    path = Path(path)
    specs = load_json(path)
    if not isinstance(specs, list) or not 1 <= len(specs) <= 128:
        raise ValueError('Instrument manifest must be a list with 1 to 128 entries')
    presets = []
    data_size = 0
    for spec in specs:
        if (not isinstance(spec, dict) or not {'name', 'preset'} <= spec.keys()
                or spec.keys() - {'name', 'preset', 'output_bus_channels', 'event_outputs'}):
            raise ValueError('Instrument manifest entries require name and preset')
        name, filename = spec['name'], spec['preset']
        if not isinstance(name, str) or not name.strip() or '\0' in name or len(ui_string(name)) >= 4096:
            raise ValueError('Invalid instrument name')
        if not isinstance(filename, str) or not filename or '\0' in filename:
            raise ValueError('Expected a path to a local .vstpreset')
        preset_path = path.parent / filename
        if preset_path.suffix.lower() != '.vstpreset':
            raise ValueError('Expected a local .vstpreset')
        data_size += preset_path.stat().st_size
        if data_size >= MAX_ARCHIVE_BYTES:
            raise ValueError('Combined presets exceed the supported archive limit')
        uid, chunks = split_vst3_preset(preset_path.read_bytes())
        if not chunks.get('Comp'):
            raise ValueError(f'Preset has no VST3 component state: {preset_path.name}')
        bus_channels = spec.get('output_bus_channels', [2])
        event_outputs = spec.get('event_outputs', 0)
        if (not isinstance(bus_channels, list) or not 1 <= len(bus_channels) <= 128 or bus_channels[0] != 2
                or any(type(channels) is not int or channels not in (1, 2) for channels in bus_channels)):
            raise ValueError('output_bus_channels requires a stereo first output and mono or stereo remaining buses')
        if type(event_outputs) is not int or event_outputs not in (0, 1):
            raise ValueError('event_outputs must be 0 or 1')
        presets.append(InstrumentPreset(name, uid.upper(), chunks['Comp'], chunks.get('Cont', b''),
                                        tuple(bus_channels), event_outputs))
    return presets


class NativeArchive:
    """Write class declarations, object lengths, and archive-local references."""

    def __init__(self):
        self.data = bytearray()
        self.classes = {}
        self.positions = {}

    def write(self, data):
        self.data.extend(data)

    def pack(self, fmt, *values):
        self.write(struct.pack('>' + fmt, *values))

    def string(self, value, *, localized=False):
        self.write(pack_string(ui_string(value) if localized else cstring(value)))

    def _declare(self, name, version, marker):
        self.classes[name] = (len(self.data), version)
        self.write(marker)
        self.string(name)
        self.pack('H', version)

    def base(self, name, version=0):
        if name not in self.classes:
            self._declare(name, version, BASE_CLASS)

    @contextmanager
    def object(self, name, version=0, *, key=None):
        if name in self.classes:
            offset, original_version = self.classes[name]
            if original_version != version:
                raise ValueError(f'Conflicting class versions for {name}')
            self.pack('Q', CLASS_REFERENCE | offset)
        else:
            self._declare(name, version, OBJECT_CLASS)
        size_position = len(self.data)
        self.write(NULL_OBJECT)
        start = len(self.data)
        if key is not None:
            if key in self.positions:
                raise ValueError(f'Duplicate archive object key: {key}')
            self.positions[key] = start - len(NULL_OBJECT)
        yield
        struct.pack_into('>Q', self.data, size_position, len(self.data) - start)

    def reference(self, key):
        self.pack('Q', self.positions[key])

    def attributes(self, fields):
        with self.object('FAttributes'):
            self.write(encode_attrs(fields))

    def int_property(self, name, value, kind=1):
        self.pack('4sHq', name, kind, value)


def placement(writer, length_ticks):
    writer.pack('HddQ', 0, 0.0, length_ticks, 0)


def list_node(writer, name, count):
    writer.string(name, localized=True)
    writer.pack('I', 0)
    writer.reference('tempo')
    writer.reference('meter')
    writer.pack('I', count)


def track_list_header(writer, count, name=''):
    if name:
        writer.string(name, localized=True)
    else:
        writer.pack('I', 0)
    writer.pack('IdHI', 1, 1.0, 0, count)


def tempo_and_meter(writer, timeline, meter):
    with writer.object('MTempoTrackEvent', 3, key='tempo'):
        writer.pack('I', len(timeline.points))
        for point, seconds in zip(timeline.points, timeline.seconds):
            writer.pack('fddH', 60 / point['bpm'], seconds, point['beat'] * PPQ, point['curve'] == 'linear')
        writer.pack('fHI', timeline.points[0]['bpm'], 0, 1)
        writer.int_property(b'kcoL', 0, 0x0801)
        writer.write(bytes(4 * len(timeline.points)))
    with writer.object('MSignatureTrackEvent', 3, key='meter'):
        writer.pack('I', len(meter))
        events = []
        for index, point in enumerate(meter):
            ticks = round(point['beat'] * PPQ)
            n, d = point['numerator'], point['denominator']
            if abs(point['beat'] * PPQ - ticks) > 1e-8 or ticks > 0x7fffffff:
                raise ValueError('Native signatures require integer 480-PPQ positions')
            writer.pack('iHHQ', ticks, n, d, 0)
            fields = [integer('Flags', 8 if index == 0 else 0), number('Start', point['bar']),
                      number('Length', 1.0), integer('Bar', point['bar']), integer('Numerator', n),
                      integer('Denominator', d), integer('TimeSignatureDisplayFlags', 0), integer('Position', ticks)]
            events.append((cstring('MTimeSignatureEvent'), (0x4000000000000000 + index).to_bytes(8, 'big'), fields))
        writer.pack('I', 2)
        writer.int_property(b'ScoL', 0)
        writer.pack('4sH', b'sklC', 2)
        writer.attributes([Field('SignatureEvent', 2, 201, events)])


def automation(writer, ticks, channel_index, *, instrument=False):
    with writer.object('MAutomationNode', 1):
        list_node(writer, 'Automation', 0)
        writer.pack('H', 1)
        with writer.object('MAutomationTrackEvent', 1):
            placement(writer, ticks)
            with writer.object('MAutoListNode'):
                writer.write(NULL_OBJECT)
                writer.reference('tempo')
                writer.reference('meter')
                writer.pack('I', 0)
            writer.pack('I', 0)
            automation_track = f'automation-{channel_index}'
            with writer.object('MAutomationTrack', 2, key=automation_track):
                writer.pack('HIQ', 0, 2, 0)
            writer.pack('IQQIHI', channel_index, 0, 0, 4, 0x0100, 4 if instrument else 8)
        writer.reference(automation_track)
        writer.pack('H', 0)


def io_folder(writer, timeline, meter, seconds, ticks):
    with writer.object('MFolderTrack', key='io-folder'):
        placement(writer, seconds)
        with writer.object('MTrackList'):
            track_list_header(writer, 1, 'Inputs/Outputs')
            with writer.object('MDeviceTrackEvent', key='output-track'):
                placement(writer, ticks)
                with writer.object('MListNode'):
                    writer.string(STEREO_OUT, localized=True)
                    writer.pack('I', 0)
                    tempo_and_meter(writer, timeline, meter)
                    writer.pack('I', 0)
                writer.pack('I', 0)
                with writer.object('MTrack', 2):
                    writer.pack('H', 0)
                    writer.string(STEREO_OUT_PATH)
                    writer.pack('I', 0)
                writer.write(bytes(12))
                automation(writer, ticks, 0)
        writer.pack('I', 4)
        writer.int_property(b'FveD', int.from_bytes(b'FAsM', 'big'))
        writer.int_property(b'HxiF', 20)
        writer.int_property(b'dpxE', 0)
        writer.int_property(b'oloS', 0)
        with writer.object('MTrack', 2):
            writer.pack('HQ', 2, 0)
        writer.write(bytes(20))


def midi_part(writer, label, events, ticks):
    with writer.object('MMidiPartEvent', 2):
        placement(writer, ticks)
        writer.base('MPartNode')
        with writer.object('MMidiPart', 2):
            list_node(writer, label, len(events))
            if events:
                first = 'MMidiEvent' not in writer.classes
                writer.pack('B', 7 if first else 0)
                if first:
                    writer.base('MMidiEvent', 2)
                    for name, version in (('MMidiNote', 1), ('MMidiPolyPressure', 0), ('MMidiAfterTouch', 0),
                                          ('MMidiProgramChange', 0), ('MMidiController', 0),
                                          ('MMidiPitchBend', 0), ('MMidiSysex', 0)):
                        with writer.object(name, version):
                            pass
                for event in events:
                    writer.write(encode_event(event))
        writer.pack('I', 1)
        writer.int_property(b'treV', 0)
        writer.pack('II', 1, 0)


def instrument_track(writer, devices, index, music, preset, ticks):
    label = music.get('name', preset.name)
    if len(ui_string(label)) >= 4096:
        raise ValueError('Track name is too long for the native MIDI part')
    with writer.object('MInstrumentTrackEvent', 4, key=f'track-{index}'):
        placement(writer, ticks)
        with writer.object('MListNode'):
            list_node(writer, label, 1)
            midi_part(writer, label, music['events'], ticks)
        writer.pack('I', 1)
        writer.int_property(b'Dcer', 0)
        writer.base('MMidiTrack', 7)
        with writer.object('MInstrumentTrack', 10):
            writer.pack('H', 1)
            writer.string('VST Multitrack')
            writer.pack('Ii', 8, -88888)
            writer.write(encode_attrs(devices.instrument(index, label, preset)))
            writer.pack('H', 3)
            writer.string('All MIDI Inputs')
            writer.pack('I', 0)
            writer.string('All MIDI Inputs')
            writer.write(bytes(19) + OBJECT_CLASS)
        writer.pack('IQ', index + 45, 0)
        automation(writer, ticks, index + 45, instrument=True)
        writer.write(OBJECT_CLASS + bytes(5))
        writer.attributes([])


def media_pool(writer, output):
    folder = str(output.parent).rstrip('\\/') + '\\'
    writer.base('FPath')
    with writer.object('FNPath'):
        writer.string(output.stem, localized=True)
        writer.write(bytes(20))
        writer.pack('HH', 1, 1)
        writer.string(folder, localized=True)
    with writer.object('PPool', 5):
        with writer.object('GTree', 2):
            with writer.object('GTreeEntry', 3):
                writer.pack('QHI', 0, 0x260, 3)
                for index, label in enumerate(('Audio', 'Video', 'Trash'), 1):
                    with writer.object('GTreeEntry', 3):
                        writer.pack('QHI', 0, 0x242, 0)
                        writer.string(label, localized=True)
                        writer.pack('I', index)
                writer.string('Media', localized=True)
                writer.pack('I', 0)
            writer.pack('I', 5)
        writer.write(NULL_OBJECT)
        with writer.object('FNPath'):
            writer.string(output.name, localized=True)
            writer.write(b'NDPR')
            for label in ('cpr', 'cpr', 'Cubase Project File'):
                writer.string(label, localized=True)
            writer.pack('IB', 1, 0)
            writer.string(folder, localized=True)
        writer.write(bytes(21))
        writer.pack('iIHQHB', -1, 10, 1, 0, 0, 1)
        with writer.object('PersistentSoundProfiles'):
            writer.write(OBJECT_CLASS + NULL_OBJECT)


def arrangement_setup(writer, sample_rate, seconds):
    with writer.object('PArrangeSetup', 8):
        writer.pack('QIddIdIIfI', 0, 1, 1.0, max(600.0, seconds), 1, 1.0, 5, 0, sample_rate, 24)
        writer.pack('QIdI', 0, 1, 1.0, 6)
        writer.write(bytes(12))
        writer.pack('ddII', 1.0, 1.0, 0, 100)
        writer.write(b'WAVE')
        for label in ('wav', 'wav', 'Wave File'):
            writer.string(label, localized=True)
        writer.write(b'int24' + bytes(5))


def arrangement(output, timeline, meter, end_beats, tracks, presets, sample_rate, devices):
    writer = NativeArchive()
    writer.base('GDocument')
    writer.base('CmObject')
    end_seconds = timeline.beat_to_seconds(end_beats)
    project_seconds = max(600.0, end_seconds)
    ticks = timeline.seconds_to_beat(project_seconds) * PPQ
    with writer.object('PArrangement', 4):
        for name, version in (('MGroupEvent', 0), ('MPartEvent', 1), ('MEvent', 1), ('CmIDLink', 0)):
            writer.base(name, version)
        with writer.object('MRoot', 6):
            placement(writer, project_seconds)
            writer.base('MListNode')
            writer.base('MDataNode')
            with writer.object('MTrackList'):
                track_list_header(writer, 1 + len(tracks))
                writer.base('MTrackEvent', 2)
                io_folder(writer, timeline, meter, project_seconds, ticks)
                for index, (track, preset) in enumerate(zip(tracks, presets), 1):
                    instrument_track(writer, devices, index, track, preset, end_beats * PPQ)
            writer.pack('I4sH', 2, b'IMpl', 0x12)
            with writer.object('PInstrumentPool'):
                writer.write(encode_attrs([group('list', [integer('ownership', 1)])]))
            writer.pack('4sH', b'SACM', 0x22)
            with writer.object('PControllerAutomationSetup'):
                writer.write(encode_attrs([integer('recordMode', 1), integer('mergeMode', 3)]))
            writer.write(bytes(6))
            media_pool(writer, output)
            with writer.object('MMarkerTrackEvent'):
                placement(writer, ticks)
                with writer.object('MListNode'):
                    list_node(writer, 'Markers', 0)
                writer.pack('I', 0)
                with writer.object('MTrack', 2):
                    writer.pack('HQ', 2, 0)
                writer.write(bytes(20))
            writer.reference('tempo')
            writer.reference('meter')
            with writer.object('MAutoFadeSetting'):
                writer.pack('Hd', 0, 0.01)
                writer.base('MInterpolator')
                for start in (0., 1., 0., 1.):
                    with writer.object('MLinearInterpolator'):
                        writer.pack('I8d', 2, 0., start, 1., 1. - start, 0., 1., 0., 1.)
            root_keys = ['io-folder', 'output-track', *(f'track-{index}' for index in range(1, len(tracks) + 1))]
            writer.pack('H', len(root_keys))
            for index, key in enumerate(root_keys, 1):
                writer.pack('H', index)
                writer.reference(key)
            writer.write(NULL_OBJECT)
        arrangement_setup(writer, sample_rate, project_seconds)
        writer.write(bytes(28))
    return bytes(writer.data)


def single_object(name, version, payload):
    writer = NativeArchive()
    writer.base('CmObject')
    with writer.object(name, version):
        writer.write(payload)
    return bytes(writer.data)


def version_payload():
    preamble = b''.join(pack_string(cstring(value)) for value in ('Cubase', 'Version 15.0.21', 'Apr 15 2026'))
    return (preamble + struct.pack('>I', 400) + pack_string(cstring('WIN64')) + struct.pack('>I', 0)
            + pack_string(cstring('UTF-8')) + pack_string(cstring('en')))


def media_attributes(output, sample_rate, base_tempo, signature):
    signature_value = Field('Object', 2, 20, (
        cstring('CmRational'), (0x4100000000000000).to_bytes(8, 'big'),
        [integer('Numerator', signature['numerator']), integer('Denominator', signature['denominator'])],
    ))
    values = [
        ('AudioSampleFormat', 2, integer('Long', 1)),
        ('AudioSampleRate', 2, number('Float', sample_rate)),
        ('AudioSampleSize', 2, integer('Long', 24)),
        ('MediaAuthor', 0, Field('String', 8, 0, b'')),
        ('MediaProjectName', 0, text('String', output.stem, localized=True)),
        ('MediaType', 2, text('String', 'Prj', localized=True)),
        ('MusicalSignature', 2, signature_value),
        ('MusicalTempo', 2, number('Float', base_tempo)),
    ]
    cls = cstring('StMedia::PStringIDMediaAttribute')
    items = [
        (cls, (0x4100000000000000 + index).to_bytes(8, 'big'),
         [text('ID', key), integer('Type', value.typ), integer('Flags', flags), value])
        for index, (key, flags, value) in enumerate(values, 1)
    ]
    return encode_attrs([Field('PAttr', 2, 201, items)])


def riff_root(name, class_name, archive):
    root = pack_string(cstring(name)) + pack_string(class_name.encode('ascii'))
    return struct.pack('>4sQ', b'ROOT', len(root)) + root + struct.pack('>4sQ', b'ARCH', len(archive)) + archive


def check_project(data, timeline, meter, tracks, presets, end_beats, sample_rate):
    chunks = riff_chunks(data)
    roots = root_archives(data, chunks)
    main = read_archive(data, chunks, roots['Arrangement1'])
    main.validate_class_registry()
    _, _, links = root_id_table(main)
    expected_links = ['MFolderTrack', 'MDeviceTrackEvent'] + ['MInstrumentTrackEvent'] * len(tracks)
    if [(key, node.name) for key, node in links] != list(enumerate(expected_links, 1)):
        raise ValueError('Root track references failed readback')
    parsed_tempo, _, mode = read_tempo(data, main.root.get('MTempoTrackEvent'))
    if mode['fixed_tempo'] or len(parsed_tempo) != len(timeline.points):
        raise ValueError('Tempo map failed readback')
    for parsed, expected in zip(parsed_tempo, timeline.points):
        if (not math.isclose(parsed['beat'], expected['beat'], rel_tol=1e-15, abs_tol=1e-12)
                or parsed['bpm'] != expected['bpm'] or parsed['curve'] != expected['curve']):
            raise ValueError('Tempo point failed readback')
    parsed_meter, *_ = read_meter(data, main.root.get('MSignatureTrackEvent'))
    expected_meter = [dict(beat=round(point['beat'] * PPQ) / PPQ,
                           numerator=point['numerator'], denominator=point['denominator']) for point in meter]
    if parsed_meter != expected_meter:
        raise ValueError('Time signatures failed readback')
    setup = main.root.get('PArrangeSetup')
    if struct.unpack_from('>f', data, setup.data_start + 48)[0] != sample_rate:
        raise ValueError('Project sample rate failed readback')

    devices = read_archive(data, chunks, roots['Devices'])
    values = devices.root.get('FAttributes')
    attrs, stop = read_attrs(data, values.data_start, values.end)
    if stop != values.end:
        raise ValueError('Trailing device attributes')
    fields = dict(walk(attrs))
    if fields[('VST Mixer', 'Output Channels', '0', 'OwnInputBus', 'Bus UID')].value != STEREO_OUT_ID:
        raise ValueError('Stereo output failed readback')
    if not tracks:
        return
    project = Project(data)
    if len(project.tracks) != len(tracks):
        raise ValueError('Instrument track count failed readback')
    for node, info, events, score, preset in zip(project.tracks, project.info, project.events, tracks, presets):
        if info['name'] != score.get('name', preset.name) or info['plugin_uid'] != preset.uid:
            raise ValueError('Instrument identity failed readback')
        if abs(info['part_beats'] - end_beats) > 1e-8:
            raise ValueError('MIDI part duration failed readback')
        compare_events(events, score['events'])
        instrument = node.get('MInstrumentTrack')
        values, _ = read_attrs(data, instrument.data_start + 29, instrument.end)
        parsed = dict(walk(values))
        plugin = ('Synth Slot', 'Plugin')
        channel = ('Synth Slot', 'Output Channels', '0', 'Output Channel')
        if (parsed[plugin + ('audioComponent',)].value != preset.component
                or parsed[plugin + ('editController',)].value != preset.controller
                or parsed[plugin + ('Active',)].value != 1
                or parsed[('OutputBusValue', 'Value')].value != STEREO_OUT_ID
                or parsed[channel + ('OutputBusValue', 'Value')].value != STEREO_OUT_ID
                or text_value(parsed[plugin + ('Original Plugin Name',)]) != preset.name):
            raise ValueError('Instrument state or output routing failed readback')


def native_tempo(points):
    normalized = []
    for point in TempoMap(points).points:
        encoded = struct.pack('>f', 60 / point['bpm'])
        seconds_per_beat = struct.unpack('>f', encoded)[0]
        if 60 / seconds_per_beat > 1000:
            # Rounding 0.06 to float32 can exceed the supported upper BPM bound.
            encoded = (int.from_bytes(encoded, 'big') + 1).to_bytes(4, 'big')
            seconds_per_beat = struct.unpack('>f', encoded)[0]
        normalized.append(dict(point, bpm=60 / seconds_per_beat))
    return TempoMap(normalized)


def build_project(output, performance, presets, ports, sample_rate):
    if performance is None:
        if presets:
            raise ValueError('An instrument manifest requires a performance file')
        track_data, end_beats = [], 4.0
        tempo_points = [dict(beat=0, bpm=120, curve='step')]
        meter_points = [dict(beat=0, numerator=4, denominator=4)]
    else:
        if not isinstance(performance, dict):
            raise ValueError('Performance must be a JSON object')
        p = validate_performance(performance)
        track_data, end_beats = p['tracks'], p['end_beats']
        if [track['template_index'] for track in track_data] != list(range(1, len(presets) + 1)):
            raise ValueError('Performance tracks and instrument presets must correspond in order')
        if p['schema_version'] == 2:
            tempo_points, meter_points = p['tempo_map'], p['meter_map']
        else:
            tempo_points = [dict(beat=0, bpm=p['bpm'], curve='step')]
            meter_points = [dict(beat=0, numerator=p['meter'][0], denominator=p['meter'][1])]
    timeline = native_tempo(tempo_points)
    meter = validate_meters(meter_points)
    mixer = MixerDevices(ports)
    main = arrangement(output, timeline, meter, end_beats, track_data, presets, sample_rate, mixer)
    if len(main) >= MAX_ARCHIVE_BYTES:
        raise ValueError('Arrangement exceeds the supported 32 MiB archive limit')
    device_fields = mixer.settings(timeline.beat_to_seconds(end_beats))
    guid = pack_string(cstring(uuid4().hex.upper()))
    metadata = media_attributes(output, sample_rate, timeline.points[0]['bpm'], meter[0])
    archives = [
        riff_root('Version', 'PAppVersion', single_object('PAppVersion', 2, version_payload())),
        riff_root('Arrangement1', 'PArrangement', main),
        riff_root('ComputerGuid', 'CmString', single_object('CmString', 0, guid)),
        riff_root('Devices', 'FAttributes', single_object('FAttributes', 0, encode_attrs(device_fields))),
        riff_root('Metadata', 'StMedia::PAttributes', single_object('StMedia::PAttributes', 0, metadata)),
    ]
    body = b''.join(archives)
    output_data = struct.pack('>4sQ4s', b'RIF2', len(body), b'NUND') + body
    check_project(output_data, timeline, meter, track_data, presets, end_beats, sample_rate)
    return output_data


def valid_output_port(value):
    if not value:
        return True
    parts = value.split('|', 2)
    return len(parts) == 3 and parts[0] == 'O' and all(part.strip() for part in parts[1:]) and '\0' not in value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--performance', type=Path, help='Authored music performance JSON')
    parser.add_argument('--instruments', type=Path, help='JSON mapping tracks to local .vstpreset files')
    parser.add_argument('--sample-rate', type=int, choices=(44100, 48000, 88200, 96000), default=48000)
    parser.add_argument('--output-ports', nargs=2, metavar=('LEFT', 'RIGHT'), default=('', ''))
    args = parser.parse_args(argv)
    if (args.performance is None) != (args.instruments is None):
        parser.error('--performance and --instruments must be given together')
    if args.out.suffix.lower() != '.cpr' or args.out.exists():
        parser.error('--out must be a new .cpr path')
    if not all(valid_output_port(port) for port in args.output_ports):
        parser.error('Output ports must be Cubase O|driver|port descriptors')
    try:
        performance = load_json(args.performance) if args.performance else None
        presets = read_presets(args.instruments) if args.instruments else []
        output = args.out.resolve()
        data = build_project(output, performance, presets, args.output_ports, args.sample_rate)
        new_file(output, data)
    except (ValueError, KeyError, OSError) as error:
        print(f'CPR creation failed: {error}', file=sys.stderr)
        return 1
    print(f'Wrote {len(presets)} instrument tracks. Static readback passed. Cubase load has not been tested.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
