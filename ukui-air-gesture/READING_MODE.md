# 当前阅读挥手模式

K1当前服务使用`AIR_GESTURE_PROFILE=reading`、`AIR_GESTURE_READING_TARGET=reader`，摄像头由`AIR_GESTURE_CAMERA`指定。登录后默认进入全局手势鼠标，比出 V 字手势并停约一秒，切到挥手翻页。手势服务与PPT阅读器独立运行，通过D-Bus交互。

```sh
systemctl --user start ukui-air-gesture.service
systemctl --user start riscv-ai-reader.service
```

张开手掌，先在画面中部停稳，等待“已就绪”，再向一侧挥动。**右挥下一页，左挥上一页**。每次有效外挥只计一次；回位不产生反方向事件。每次回到起手位置，等待再次就绪后继续。手部丢失后先回位停稳，不拼接丢失前后的轨迹。

暂时失去就绪时，把完整手掌放在画面中部停稳片刻，程序会重新确认起点；不必反复寻找原来的精确坐标。已经计数的外挥仍需完成回位，在外侧停住不会直接变成下一次动作。

识别使用最新帧，不积累旧帧；过期结果不会触发翻页。横移幅度随手掌宽度调整，允许自然的小幅斜向移动。小幅动作先显示待确认，继续明确外挥或回到起手位置后才计数；手指弯曲收手、无效手形或确认超时会取消，避免结束操作时多翻一页。轻微越界仅在刚刚连续跟踪到完整张开手掌时允许短时延续；新出现、丢失后重现或严重残缺的边缘手形不能直接触发。当前palm/pose模型仍默认各4线程。

翻页保存一个最新目标页。连续挥动时按顺序更新目标页并限制在文档边界，慢渲染期间合并后续目标，不逐条堆积旧按键。程序通过`org.riscv.AIReader1.GetState`取得当前页和阅读器会话，向同一D-Bus唯一所有者调用`GotoPage`，确认实际页码后才记录完成。目标过期或投递失败会取消，不自动重试；阅读器关闭时返回不可用，不转为全局按键。

识别次数、目标页和已确认页分别记录。快速连续挥动时可以跳过中间页，最终页码对应累计目标；复杂页面渲染期间仍可能等待。当前页文字和语音上下文使用阅读器确认的页面，不使用尚未确认的目标页。

桌面小手图标表示手掌可见性，移开后自动隐藏；图标出现不等于外挥或翻页已完成。完整画面仅用于按需校准，可在手动启动前设置`AIR_GESTURE_READING_PREVIEW=1`；已有实例须先停止。关闭大预览不会关闭手势识别或小手反馈。

不保存摄像头图像。当前`AIR_GESTURE_EVENT_LOG`仅记录结构化状态和方向事件。计数初值等校准选项属于程序的诊断能力，当前服务不会加载旧诊断快照。

需要重放漏识别问题时，可临时设置`AIR_GESTURE_TRACE_LANDMARKS`为私有诊断文件路径，记录逐帧关键点坐标、采样时间、结果延迟和判定状态；仍不保存图像。该选项默认关闭，诊断结束后取消。

运行纯单元测试：`python3 -B -m unittest discover -s tests -p 'test_*.py'`。完整场景还需核对真实挥手、PPT页码、当前页文本和语音回答。

## 无手时的资源控制

连续无手两秒后，使用内存中的64×48灰度缩略图检查局部画面变化；场景变化可提前触发手掌检测，静态场景每三秒保留一次完整检测作为兜底。曝光整体变化与少量噪点不会触发完整模型。检测到手后立即恢复原有姿态跟踪；刚丢手时保留原有快速重检，回位与计数状态机不变。缩略图不写入磁盘。

OpenCV预处理限制为一线程，ORT手掌/姿态模型仍按各自配置运行。`recognition_state`中的`palm_model_runs`、`pose_model_runs`、`palm_search_skips`可用于核对实际检测频率。CPU对比应使用整个服务cgroup的CPUUsageNSec差值，避开模型初始化，并确认测量期间没有手。

## 演示结束后返回桌面

当前`reading`模式且`AIR_GESTURE_READING_TARGET=reader`时，新增独立的结束动作：

1. 等AI报告当前页演讲备注已保存。
2. 张开手掌放在画面中央，等相机反馈“握拳返回桌面已就绪”。准备至少需要0.45秒；至少三根手指完整可见，第四根仍须满足有限几何范围。
3. 在原位置握拳，保持约1.2秒，收到一次返回桌面反馈后移开手。

保持握拳只触发一次。开掌准备采用滚动参考位置，可自然移入中央；相机将握拳准备与滑动就绪分别标明，未满足时显示具体准备原因。仅尚未armed的opening阶段，前后均为新鲜、中央、有效开掌时，可容忍首次完整检测造成的不超过1.2秒采样间隔；两帧各自仍须满足原1秒新鲜度，失手或坏几何会清除该资格。已armed、closing和holding继续使用原0.9秒间隔上限。准备完成后须在两秒内形成有效拳态，短暂的过渡几何异常不会计入保持。真正闭拳后才固定腕部与MCP中点，保持至少1.2秒且有四个严格闭拳采样，触发帧本身也须严格闭拳；持拳期间明显移动、手部丢失、超时帧或偏离中央会取消。掌体尺寸使用腕部和MCP的二维尺度，避免握拳或转手时仅因横向跨度变窄而丢失。左右挥手的采样与中心复位保持原逻辑。动作失败仅记录错误，不自动重试，也不降级为全局按键。

持拳采用有限迟滞：入拳与触发仍要求平均张开度不超过115度、四指各自不超过135度。已经建立的持拳中，平均不超过125度且四指各自不超过145度的近阈值帧只延续定锚保持时间，不增加严格样本数，也不会触发动作；明显松开仍立即清本轮保持。时间足够但当前不是严格闭拳或严格样本不足时，相机显示“请保持握拳，正在确认；张开手可取消”，不会显示0秒完成。

该动作通过设备已有`wlrctl`向Wayland合成器显式请求最小化所有尚未最小化的普通窗口，并回读确认没有剩余未最小化窗口；不使用全局桌面toggle，因此反复“返回桌面→语音打开PPT→返回桌面”不会被旧toggle状态反向恢复。事件投递标记为`wayland_minimized_verified`；翻页仍使用阅读器D-Bus接口。返回桌面后暂停对隐藏PPT的翻页，丢弃未投递的翻页目标；已经送达阅读器的UNO请求先等待结束，最多等待三秒，超时则取消本次返回桌面并报告错误，不在翻页未完成时隐藏窗口。手动从任务栏恢复受管PPT窗口，或语音重新打开后，须由阅读器按精确Impress app_id和窗口标题确认该文档已恢复可见，才解除暂停并重置手势准备。可见性查询须开始于桌面动作完成之后，且结果不超过两秒；隐藏、未知、旧缓存或其他窗口可见都不会恢复翻页。新`session_id`同样需要有效可见性确认，重新张开手掌后才能继续操作。此动作本身不会替用户生成、保存或关闭文档。若最小化已投递但确认失败，桌面状态可能不确定，同样暂停翻页，待该PPT恢复可见并通过确认后继续；不会因超时重复切换桌面。

诊断仅新增标量：`desktop_decision_gate`、`desktop_reset_reason/count`、`desktop_last_reset_*`保留取消原因与此前几何；`desktop_open_visible_fingers`、`desktop_open_border_mask`与`desktop_open_frame_margin`说明开掌边界，`desktop_prepared`及`desktop_preparation_feedback`说明准备状态，`desktop_open_gap_preserved`标记有限startup间隔容忍；`desktop_openness`、四指角度及`desktop_max_finger_angle`说明拳态门槛；`desktop_fist_qualification`区分strict/soft/open，`desktop_hold_samples`与`desktop_hold_strict_samples`仅计严格样本，`desktop_hold_soft_samples`记录续持帧，距离、age/gap与arming/hold秒数说明位置和时序。`reading_paused_for_desktop`及`reading_resume_gate`说明暂停和可见性恢复门槛；即时取消事件为`desktop_gesture_cancelled`。这些诊断不记录图像或原始关键点序列。

这项扩展仅属于新的阅读模式。openKylin镜像内原版`ukui-air-gesture 4.24.0.0-ok1.10`的握拳动作是截图，现有legacy模式仍保持截图，未被替换。依据为本机保留的原版镜像rootfs中`gesture_classifier.py`的`_on_ptrsc_triggered()`及`gesture_actions.py`的`ptrsc()`；原版调用列表未包含返回桌面。

## 前台白板的系统鼠标

全局手势鼠标模式下，白板取得焦点后，先分开拇指和食指，移动食指定位，捏合后移动即可拖动，分开两指松开左键。悬停时食指尖（关键点 8）按镜像横坐标映射到桌面，纵坐标保持同向。捏合过程中锁定收拢前的食指落点，按住后按腕部与四个掌指关节的平均位移拖动，避免弯曲食指时把按下落到目标以外。悬停和拖动分别按采样时间滤波，短暂的小幅往返保持指针稳定，持续同向位移或快速移动时提高跟随速度。白板活动期间隐藏小手提示，并暂停 PPT 翻页和握拳返回桌面。从白板切到其他应用后，按全局鼠标规则继续操作。

白板仅在前台时每隔约 200–250 毫秒原子更新同一用户的 `$XDG_RUNTIME_DIR/okrva-whiteboard-active`，内容为 `time.monotonic()` 的秒数，失焦、关闭时移除。服务接受最近 0.8 秒内的标记。沿用阅读服务现有相机和模型，指针设备在鼠标模式收到新鲜关键点后建立。失焦、关闭和手部采样中断超过 0.70 秒均松开左键。短暂漏检会冻结指针，重获时若掌心位置跳变超过桌面归一化距离 0.18，会先松开再定位。

捏合量使用经画幅比例校正的两指尖二维距离，除以掌宽（5 到 17）与腕到中指掌指关节长度（0 到 9）两者中的较大值。充分分指（默认比率达到 0.68）后，连续两次不超过 0.48 时按下，达到 0.68 时松开。自然指向时张幅较小，连续两个不低于 0.30 的观测也能建立准备位置；此时还要比准备张幅至少收拢 0.11 且降到其 65% 以下才会进入按下确认。连续两段明确收拢时进入按下区即可落键；从稳定位置突然出现的一次低值仍需下一次紧捏观测确认。两只手使用相同的相对距离和时序判定。短时漏检不增加确认次数，保持捏合入镜时需先分指再收拢。需要校准时可在手势服务 environment 中分别设置 `AIR_GESTURE_WHITEBOARD_PINCH_PRESS` 和 `AIR_GESTURE_WHITEBOARD_PINCH_RELEASE`，满足 `0 < press < release <= 2`。设置后重启手势服务。

运行时需要与白板同一用户、同一 Wayland 会话，并能在该会话的 registry 中绑定 `zwlr_virtual_pointer_manager_v1` 版本 1 或更高。Python 通过会话 socket 持久发送绝对移动、左右键和 frame 请求，关闭时确认此前的释放请求已由合成器处理。每秒至多一条 `whiteboard_pointer_sample` 记录捏合比率及此间极值、准备状态、阈值、模型手别和归一化屏幕坐标；`whiteboard_pointer_button` 单独记录按下和松开事件及原因。这些诊断不包含原始关键点或图像。此路径只依赖 Python 标准库。合成器未提供协议时，服务记录 `whiteboard_pointer_error`，可继续用实体鼠标操作白板。[Wayland 虚拟指针协议](https://github.com/swaywm/wlr-protocols/blob/master/unstable/wlr-virtual-pointer-unstable-v1.xml)

部署器会从 `ukui-air-gesture/app/python/` 复制模块到 `/usr/local/share/ukui-air-gesture/python/`。为现有设备更新此功能需同步 `reading_runtime.py`、`reading_feedback.py`、`desktop_reading.py`、`queued_reading.py`、`whiteboard_pointer.py`、`pointer_filter.py`、`desktop_pointer_mode.py`、`mode_switch_gesture.py` 和 `wayland_pointer.py`，然后执行 `systemctl --user restart ukui-air-gesture.service`。已投递给阅读器的翻页请求可能仍会完成。


## 全局手势鼠标与翻页切换

K1 登录后默认开启全局手势鼠标。比出 V 字手势并停约一秒，切到挥手翻页，再按一次切回，桌面通知显示当前模式。选择在本次 Wayland 登录内生效，下一次登录恢复全局手势鼠标。

- 食指移动系统光标，拇指和食指短捏、松开为左键，捏住移动手掌可拖动。
- 在同一位置先后两次短捏可双击。两次之间需识别到手指松开，间隔须在 1.35 秒内。
- 拇指和中指捏合触发右键。右键菜单打开后，移动食指定位，用拇指和食指捏合选中菜单项。
- 切换到挥手翻页时，释放虚拟鼠标按键并清除待发点击，此时右挥下一页、左挥上一页。切回鼠标时清除尚未投递的翻页目标。

可以在桌面终端用命令查看或切换当前模式。

```sh
python3 /usr/local/share/ukui-air-gesture/python/desktop_pointer_mode.py status
python3 /usr/local/share/ukui-air-gesture/python/desktop_pointer_mode.py toggle
```

已有 K1 设备可在 labwc 桌面终端从仓库目录运行 `python3 deploy/helpers/configure-gesture-shortcut.py`，合并并重载快捷键配置。
