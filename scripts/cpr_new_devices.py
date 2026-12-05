"""Host channel and VST3 attributes for newly authored Cubase 15 archives."""

from itertools import count
from struct import pack

from cpr_fields import Field


STEREO_OUT = 'Stereo Out'
STEREO_OUT_ID = 6
STEREO_OUT_PATH = r'VST Mixer\Channels\OutputChannel'


def cstring(value):
    return value.encode('utf-8') + b'\0'


def ui_string(value):
    return cstring(value) + b'\xef\xbb\xbf'


def integer(name, value):
    return Field(name, 1, 0, value)


def number(name, value):
    return Field(name, 4, 0, value)


def text(name, value, localized=False):
    return Field(name, 8, 0, ui_string(value) if localized else cstring(value))


def group(name, fields):
    return Field(name, 2, 6, fields)


def groups(name, values):
    return Field(name, 2, 5, values)


def strings(name, values):
    return Field(name, 2, 4, [ui_string(value) for value in values])


def integers(name, values):
    return Field(name, 2, 2, values)


def guid(name, uid):
    return group(name, [text('GUID', uid, localized=True)])


def fixed_control(name, value, minimum, maximum):
    return group(name, [integer('Value', value), integer('Min', minimum), integer('Max', maximum)])


def speakers(positions=(1, 2)):
    return integers('Type', list(positions))


def bus(name, uid, kind, positions=(1, 2)):
    return [
        text('Name', name, localized=True),
        integer('Bus UID', uid),
        integer('Bus Type', kind),
        group('Input Arrangement', [speakers(positions)]),
        group('Output Arrangement', [speakers(positions)]),
    ]


def plugin(uid, label, plugin_id, runtime, *, inputs, outputs, event_inputs, event_outputs,
           component, controller):
    fields = [guid('Plugin UID', uid), text('Plugin Name', label, localized=True)]
    for direction, channels, count_events in (
        ('Input', inputs, event_inputs), ('Output', outputs, event_outputs),
    ):
        fields.append(integer(f'Audio {direction} Count', len(channels)))
        if channels:
            fields.append(groups(f'Audio {direction} Arrangement', [
                [speakers((0,) if count_channels == 1 else (1, 2))] for count_channels in channels
            ]))
        fields.append(integer(f'Event {direction} Count', count_events))
        if count_events:
            fields.extend([
                strings(f'Event {direction} Name', [f'Event {direction}'] * count_events),
                integers(f'Event {direction} Channel Count', [16] * count_events),
            ])
    fields.extend([
        Field('audioComponent', 2, 7, component),
        Field('editController', 2, 7, controller),
        integer('Version', 1),
        integer('Editor Size Count', 0),
        integer('Active', 1),
        text('IDString', plugin_id),
        Field('Bay Program', 8, 0, b''),
        integer('RuntimeID', runtime),
    ])
    return fields


class MixerDevices:
    """Generate local channel identities and a portable stereo output bus."""

    def __init__(self, ports):
        self.ports = ports
        self.runtime_ids = count(100)
        self.bus_ids = count(10)
        self.instrument_paths = []

    def _insert_folder(self, name, count_slots, separation, *, bypass):
        runtime_id = next(self.runtime_ids)
        slots = [
            [integer('RuntimeID', next(self.runtime_ids)), integer('State', 0), integer('SlotType', -1)]
            for _ in range(count_slots)
        ]
        return group(name, [
            integer('RuntimeID', runtime_id), integer('Bypass', bypass),
            integer('SeparationPosition', separation), groups('Slot', slots), integer('SummingMode', 1),
        ])

    def _channel(self, name, runtime, channel_type, channel_id, input_bus, output_uid):
        panner_state = pack('<ffIII', 0.5, 0.5, 4, 2, 0)
        panner = [
            guid('Default SurroundPan UID V2', 'A3CA1186A3A241FEA552717108932238'),
            guid('Default SurroundPan UID', '56535453506132737572726F756E6470'),
            fixed_control('PannerType', 2, 0, 11),
            guid('Default DownmixPan UID', '4A18B5A88A6B44D4B78F6E2FCC4746A2'),
            *plugin('44E1149EDB3E4387BDD827FEA3A39EE7', 'Standard Panner', 'Panner', next(self.runtime_ids),
                    inputs=(2,), outputs=(2,), event_inputs=0, event_outputs=0,
                    component=panner_state, controller=b''),
            integer('BypassTag', 4301),
        ]
        return [
            integer('RuntimeID', runtime), group('Name', [text('String', name, localized=True)]),
            integer('Type', channel_type), group('InputGain', [number('Value', 16383.5)]),
            integer('InputPhase', 0), group('Volume', [number('Value', 25856.0), number('AnchorValue', 0.0)]),
            self._insert_folder('InsertFolder', 16, 14, bypass=1),
            group('Panner', panner), integer('VUSelect', 1), integer('VURange', 0),
            fixed_control('Monitor', 0, 0, 2), group('OwnInputBus', input_bus),
            group('InputBusValue', [integer('Value', 0)]), group('OutputBusValue', [integer('Value', output_uid)]),
            group('RecorderBus', bus(name, next(self.bus_ids), 20)),
            integer('FreezePosition', 13), integer('Listen Mode', 0), integer('LinkedPanner', 1),
            text('IDString', channel_id),
        ]

    def instrument(self, index, name, preset):
        channel_id = 'Synth' if index == 1 else f'Synth {index}'
        self.instrument_paths.append(rf'VST Mixer\Channels\{channel_id}\Slot')
        runtime = next(self.runtime_ids)
        channel = self._channel(name, runtime, 4, channel_id, bus(name, next(self.bus_ids), 15), STEREO_OUT_ID)
        vst = plugin(preset.uid, name, f'{preset.uid}-{index - 1}', next(self.runtime_ids), inputs=(),
                     outputs=preset.output_bus_channels, event_inputs=1, event_outputs=preset.event_outputs,
                     component=preset.component, controller=preset.controller)
        vst.append(text('Original Plugin Name', preset.name, localized=True))
        midi = [
            integer('RuntimeID', next(self.runtime_ids)), text('DeviceNode Name', 'MIDI Channel', localized=True),
            text('ClassName', 'MidiChannel'), text('IDString', 'MidiChannel'), integer('NodeFlags', 8),
            group('MidiInsertFolder', [integer('Bypass Inserts', 1)]), integer('Bypass Sends', 1),
            group('Volume', [number('Value', -1.0), number('AnchorValue', -200.0)]),
            fixed_control('Pan', 0, -64, 63), integer('selectedOutput', 0),
        ]
        slot = [
            integer('RuntimeID', next(self.runtime_ids)), text('Plugin isA', 'VstCtrlInternalEffect'),
            group('Plugin', vst), integer('WasEnableBeforeFreeze', 0), integer('State', 1), integer('SlotType', -1),
            groups('Output Channels', [[integer('Output Index', 0), group('Output Channel', channel)]]
                   + [[] for _ in range(len(preset.output_bus_channels) - 1)]),
        ]
        return [*channel, group('Midi Channel', midi), integer('hasVSTi', 1), group('Synth Slot', slot)]

    def settings(self, end_seconds):
        left = [*bus('Left', 8, 18, (1,)), integer('Parent Bus UID', STEREO_OUT_ID)]
        right = [*bus('Right', 9, 18, (2,)), integer('Parent Bus UID', STEREO_OUT_ID)]
        main_bus = [*bus(STEREO_OUT, STEREO_OUT_ID, 18), groups('Child Bus', [left, right])]
        output = self._channel(STEREO_OUT, next(self.runtime_ids), 8, 'OutputChannel', main_bus, 0)
        output.append(group('OutputBus', [*bus(STEREO_OUT, 7, 11), strings('Connections', self.ports)]))
        instrument_rack = [integer('countSlots', len(self.instrument_paths)), strings('idPath', self.instrument_paths)]
        instrument_rack.extend(groups(path, [[]]) for path in self.instrument_paths)
        mixer = [
            integer('DelayCompConstrained', 0), integer('EqFastParamChange', 0),
            groups('Input Channels', []), integer('Default Input', 0),
            groups('Output Channels', [output]), integer('Default Output', 0),
            self._insert_folder('Synth Rack', 64, 0, bypass=0),
            group('Project Instruments Rack', instrument_rack), integer('MutePreSendInMute', 1),
        ]
        locators = []
        for name in ('Time', 'Time2', 'Cycle Left', 'Cycle Right', 'Punch Left', 'Punch Right'):
            seconds = end_seconds if name.endswith('Right') else 0.0
            locators.append(group(name, [number('Time', seconds), group('Domain', [integer('Type', 1), number('Period', 1.0)])]))
        transport = [*locators, fixed_control('PunchToCycleLink', 1, 0, 1), integer('RecordMode', 0),
                     integer('CycleRecordMode', 0), integer('AudioRecordMode', 0), integer('ChannelRotationdMode', 0)]
        return [strings('StoredDevices', ['Transport', 'VST Mixer']), group('Transport', transport), group('VST Mixer', mixer)]
