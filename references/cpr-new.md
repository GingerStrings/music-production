# 从零离线创建 Cubase 工程

新建任务使用 `scripts/cpr_new.py`。Python 3.10+ 标准库即可运行。工程容器、时序、立体声输出和乐器轨由脚本写入。运行时无需输入 CPR、扫描历史工程、运行插件或操作 Cubase 界面。

## 空白工程

```bash
python scripts/cpr_new.py --out work/empty.cpr
```

生成 120 BPM、4/4、48 kHz、无音乐轨的工程。`--sample-rate` 可选 `44100`、`48000`、`88200` 或 `96000`。输出必须是新 `.cpr` 路径。

空白工程使用创建器的内置回读。旧的 `cubase_project.py inspect` 面向已有乐器轨的工程。

## 工程与可编辑乐器轨

准备本次作品的演奏 JSON，见 [数据与工具](data-and-tools.md)。每轨的 `template_index` 沿用演奏 schema 的字段名，在此流程中填写 `1` 到 `N` 的轨道顺序。每条乐器轨保存一个从零拍起的 MIDI 片段。空 `events` 可创建带空片段的乐器轨。每个音源的 MIDI 演奏映射继续按相应音源参考实现。

按轨道顺序生成音源清单。`name` 是 VST3 插件名称，`preset` 是本机合法可读取的 `.vstpreset`，相对路径以清单所在目录为准。脚本读取预置中的插件类 UID 和非空 `Comp` 状态，`Cont` 状态可选。先从与作品相关的本地预置和音源记录中找匹配项。

```json
[
  {"name": "Instrument name", "preset": "presets/instrument.vstpreset"}
]
```

默认按一个立体声音频输出、一个 MIDI 输入配置。已知插件音频总线布局时，可填 `output_bus_channels`，如 `[2, 2, 1]`，表示两个立体声总线和一个单声道总线。第一个总线必须是立体声，工程只启用第一总线。插件有一个 MIDI 输出时填 `event_outputs: 1`。预置无法提供总线布局时查本机记录，避免替指定音源推测布局。

```bash
python scripts/cpr_new.py --performance work/performance.json --instruments work/instruments.json --out work/composition.cpr
```

工程中的 `Stereo Out` 接收全部乐器轨。默认留空硬件端口，可用 `--output-ports LEFT RIGHT` 写入目标机器已知的两个 `O|驱动|端口` 描述符。采样库的位置、授权和发声仍由目标机的插件环境决定。

## 支持范围

该路径依据 Windows Cubase 15.0.21 的已观察结构实现，当前为实验性。脚本独立回读时序、乐器状态、输出引用和 MIDI 事件。Cubase 实际加载、编辑和发声尚待宿主验证。按实际证据描述交付状态，用户要求纯文件操作时仍使用静态检查。

支持两版演奏 schema，以及一个激活的立体声输出的 VST3 乐器轨。音频轨、复杂路由、多输出混音和宿主自动化需要进一步实现。缺少某个指定音源的可用预置时，继续写其余可确定的编曲数据，说明缺少的具体音色状态。新建任务无需用户提供 CPR 模板。
