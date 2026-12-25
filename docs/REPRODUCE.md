# 源码复现

同款K1 / Bianbu 2.3.5新设备优先使用根目录 `./install.sh`；完整步骤见[联网构建安装说明](../deploy/INSTALL.md)。安装入口会安装依赖、编译并配置用户服务。

以下为逐组件手动复现说明，命令本身不会自动安装整套环境。手动方式需要准备外部运行库、模型和开发包；模板中的`@HOME@`需要替换，systemd参考中的`%h`是用户home说明符。

## 1. 获取并校验源码

```sh
git clone git@github.com:ZephyrLi-pro/OKRVA.git
cd OKRVA
python3 tools/verify_bundle.py
```

## 2. 获取外部vendor源并应用本项目修改

在可联网、已安装git的Linux环境执行，目标目录必须不存在：

```sh
python3 tools/fetch_vendor.py llama /your/work/vendor-llama
sh tools/build_llama_backend.sh /your/work/vendor-llama /your/work/llama-build
```

该脚本校验固定commit及补丁基线的SHA，默认仅构建GGML共享库，不安装；本方案此次已在K1完成全新object构建。需要独立server/quantize时，可在相同CMake目录另执行：

```sh
cmake --build /your/work/llama-build --parallel 2 --target llama-server llama-quantize
```

这两个额外target未在本方案的构建验证中完整重建，部署时需验证与系统工具版本/ABI一致。系统现有server可配合匹配版本的私有GGML库使用，不覆盖`/usr/lib`。运行配置详见Adapter模板。主模型采用修复后的IME预填充/CPU逐token生成；阅读模型单独关闭TCM并限制内存，不能把所有模型默认TCM常驻。

TTS组件被有意作为外部依赖，不在组件目录内复制整棵第三方依赖树。先填充构建脚本期望的位置，再应用补丁：

```sh
python3 tools/fetch_vendor.py tts riscv-ai-adapter/scripts/third_party/spacemit-tts
python3 tools/apply_backend_changes.py tts riscv-ai-adapter/scripts/third_party/spacemit-tts
sh riscv-ai-adapter/scripts/build_matcha_native.sh
```

需要ORT头文件/库、espeak-ng开发文件、CMake及C++17、vendor的FST依赖。保留`TTS_USE_FST=ON`、`USE_SPACEMIT_EP=OFF`。依赖下载由vendor构建定义管理；缺失时按其固定版本补齐。当前CPU Matcha不是早期失败的TTS EP加速路线。

ASR使用未经跟踪修改的官方组件：

```sh
python3 tools/fetch_vendor.py asr /your/work/model-zoo-asr
```

按该vendor的RISC-V README构建Python绑定，向`sensevoice_server.py`提供绑定的PYTHONPATH和SpacemiT ORT库。正式参数参考`deploy/systemd/kylinbot-asr-sensevoice.service`。ASR bearer token由本机新建的环境文件提供，并与客户端设置保持一致；本方案不包含旧token。

### 可选的 Qwen3-1.7B Q/K/V 融合

对单文件 Qwen3-1.7B-Q4_0 阅读模型，可以生成一份融合 Q/K/V 权重的 GGUF。新文件保留原量化权重，llama.cpp 使用已有的融合投影入口，使同层 Q/K/V 共用一次激活量化。在已安装 NumPy 的环境中，使用上面下载的 llama.cpp 源码提供的 GGUF 工具。

```sh
PYTHONPATH=/your/work/vendor-llama/gguf-py python3 tools/fuse_qwen3_qkv.py \
    /path/to/Qwen3-1.7B-Q4_0.gguf /path/to/Qwen3-1.7B-Q4_0-qkv.gguf
```

通过 `OKRVA_READING_QKV=1 ./install.sh` 可在安装时生成并校验融合文件，再将配置中的 `@READING_GGUF@` 指向该文件。默认使用原始阅读 GGUF。手动配置时使用生成文件的绝对路径。K1 在 CPU 1–3 上使用三线程、1.6 GHz，关闭 TCM。两组交替对照的 PP128 平均吞吐从 18.61 提升至 18.77 token/s（+0.85%），两组 128-token 输入的末位置分数逐位一致。

### Qwen3-1.7B IME1 词表投影

1.7B 阅读后端默认启用 Q6_K 的 IME1 单 token 词表投影，启动前要求至少 2368 MiB 可用内存。该路径保留原 RVV 权重布局，并为 IME1 额外保存约 318 MiB 的展开权重。通过 `OKRVA_READING_Q6K_IME1_DECODE=0 ./install.sh` 可关闭。手动关闭时，在阅读后端配置中设置 `SPACEMIT_Q6K_IME1_DECODE=0`，将 `--startup-min-mib` 恢复为 2048。

K1 在 1.6 GHz、三线程生成、关闭 TCM 时，同一进程交替生成 128 个 token 的平均吞吐从 2.179 提升至 2.239 token/s（+2.74%），两轮分别提升 +3.77% 和 +1.67%，生成序列、首尾分数一致。

## 3. 构建本项目

- Adapter：`python3 -m pip install ./riscv-ai-adapter`，或在隔离venv中安装。核心是Python标准库；LibreOffice Impress控制桥另用系统`python3-uno`、D-Bus等。
- 小K：按`kylin-aiassistant-lite/README.md`和真实`debian/control`安装开发依赖后，在该目录执行`debuild -b -us -uc`。RISC-V原生界面不导入QtWebEngine；仍有部分麒麟SDK链接，不能在纯净Bianbu上跳过所有SDK。React/Web Admin的生成`dist`未打包，支持该可选页的架构须按其package-lock构建前端。
- 文档CLI：在`kylin-aiassistant-lite/tools/document-reader-cli`执行`qmake reader-cli.pro`、`make -j1`；向文档MCP指定生成的可执行文件。
- KylinBot：遵循其README/Cargo.lock在RISC-V构建，保留所需Gateway/MCP/语音特性；例如在该项目执行`cargo build --release --locked`。本方案保留完整源码和原有features，不凭猜测改变特性组合。
- KWS/VAD辅助程序：按`kylinbot/tools/bianbu-kws/README.md`和`tools/bianbu-vad`说明，链接匹配的sherpa C API；C源码已提供，不把二进制当源码。
- 手势：按`ukui-air-gesture`的CMake/README构建，另准备OpenCV、ORT Python与对应ONNX。摄像头要按真实设备校准。手势服务独立启动，原有LibreOffice Impress由后台UNO桥接入。
- 系统和文档MCP：以桌面普通用户启动`system-tools`内脚本，设置本机Documents/Desktop根和reader-cli路径，接入KylinBot的sys/docs/ppt stdio服务器。完整PPT工具目录可用时，受限规划schema始终包含PPT打开和备注保存能力，由模型按整句语义选择动作及参数；执行时核对本轮参数出处、文档快照和保存回执。`semantic_only`普通聊天回退保留PPT读取，打开和保存经过受控工作流。不要放开任意shell/提权权限。

## 4. 配置与启动

`deploy/templates/`保存这台K1的脱敏应用配置；`deploy/systemd/`保存已合并的当前有效服务配置，每个服务只有一份，旧drop-in和被覆盖的启动命令不再保留。服务环境变量、CPU亲和性、优先级与K1的当前生效设置逐项核对。

这些配置对应当前K1的安装布局：Adapter位于`~/riscv-ai-adapter`，系统工具位于`~/kylin-sys-tools`，辅助程序和模型位于配置指定的用户目录。源码从本仓库构建后安装到这些位置；保留模型/库路径，填入本机新建的token。`@HOME@`需要替换成`/home/openkylin`，systemd的`%h`和`%t`由服务管理器展开。不要把模板占位符当作实际路径或密钥。

`kylinbot/tools/bianbu-kws/kws-policy.py`和同目录C源码是当前KWS的唯一源码版本；编译C辅助程序为`kylinbot-kws-gated`，与策略脚本安装到`~/.local/lib/kylinbot/`。复制`assets/wake/`中的固定提示音到`~/.local/share/kylinbot/`。当前Matcha构建与运行见`riscv-ai-adapter/scripts/README-MATCHA.md`。

手势服务的启动检查脚本需随服务一起安装（在本仓库根目录执行）：

```bash
install -Dm644 deploy/helpers/wait-gesture-ready.py ~/.local/libexec/okrva-wait-gesture-ready.py
```

配置好服务后，执行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now ukui-air-gesture.service`。已启动服务需要重载时，执行 `systemctl --user restart ukui-air-gesture.service`。启动检查等待 Wayland 桌面和配置的摄像头就绪，适用于登录时自动启动。

首先检查ASR/TTS，再启动Adapter、KylinBot和小K，配置新的配对token；最后独立启动手势和LibreOffice Impress的UNO桥（内部服务名仍为`riscv-ai-reader.service`）。正式使用`~/.local/bin/libreoffice-24.8`启动的原生Impress普通可编辑窗口，保留已有24.8配置`~/.local/share/libreoffice-24.8-trial/profile`；可语音按名称打开文档、桌面中的PPT，也可在Impress中打开其他本地演示文稿，桥跟随实际当前文档。正式桥服务不传`--file`，以无文件方式懒启动；仅恢复受控状态中最近真实打开的路径元数据，明确打开请求才加载Impress。“打开PPT”或“打开刚才那个PPT”只使用该真实历史，无有效历史时提示先打开一份PPT。停止后台桥仅清理语音上下文，不关闭用户的LibreOffice；服务使用`KillMode=process`。

桥服务固定`RVAI_LIBREOFFICE_LAUNCHER=%h/.local/bin/libreoffice-24.8`、`RVAI_IMPRESS_PIPE=rvai_trial_248_1000`，启动等待300秒；launcher负责沿用`~/.local/opt/libreoffice-24.8-trial`中的运行库。新设备若没有此启动器，安装器会在版本能力检查处停止，不能把系统24.2依赖安装当成迁移完成。

文本与语音的记录按进程生命周期清理，安装主/语音服务时同时安装清理脚本与应用菜单启动器，具体命令见[部署说明](../deploy/README.md#对话记录的进程生命周期)。最小化或隐藏窗口保留对话，实际进程退出后重新启动进入新对话。

各模型互斥驻留与内存保护保持启用：阅读ctx3072、batch128、ubatch128、parallel1，阅读生成3线程/预填充4线程，CPU0–3；按需模型空闲60秒卸载。不要为了少等待而把0.6B和1.7B无条件同时常驻。

## 5. 验证

先运行适配器单元测试（在`riscv-ai-adapter`内）：

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p 'test_*.py'
```

工具测试使用替身，详见各项目测试说明；不要将真实用户Documents用于破坏性测试。随后按五场景逐项人工验证实际副作用、当前页、答案、播报和历史。场景四应得到三个独立摘要文件；扫描页不应假称有原生文字。PPT场景在原有LibreOffice Impress中验收：语音打开PPT、手势翻页、根据当前页生成演讲备注并保存、手势返回桌面。核对保存后保持普通大幻灯片；支持的版本在底部备注栏显示讲稿，正式24.8.7显示原生底部备注栏，可拖动上缘调整高度。关闭再打开PPTX仍应保留讲稿；停止后台桥不应关闭Impress或丢失用户未保存编辑。
