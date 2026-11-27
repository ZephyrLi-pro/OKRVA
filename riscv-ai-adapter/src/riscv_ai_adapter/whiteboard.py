"""Ground a single current KylinBot turn in the live LibreOffice Draw selection."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
from typing import NamedTuple

from .backends import _system_command_text
from .reference_context import parse_reference
from .semantic_planner import object_schema

LOG = logging.getLogger(__name__)
SERVICE = 'org.okrva.Whiteboard'
ROUTE = 'model-whiteboard'
OPS = ('create_chain', 'insert_before', 'group', 'remember', 'undo', 'save', 'none')
GUIDANCE = (
    '你为 LibreOffice Draw 白板规划本轮明确要求的一次操作，只输出 JSON。'
    'create_chain=创建并顺序连接新节点；insert_before=在当前选中节点前插入新节点；'
    'group=把选中的对象归入指定名称的组；remember=记住一个选中对象以便与下一选择组合；'
    'undo=撤销上次白板编辑；save=保存当前白板；none=用户没有授权或有歧义。'
    'labels 是节点或组的名字，按用户原话和顺序抄写，不含数量、指代词、引号或“节点”“这一组”等指令词。'
    'remember、undo、save 和 none 的 labels 为 []。'
)

# Restrict eligibility to a single imperative about board objects. These are
# evidence bounds for validating the model's plan, never execution shortcuts.
COUNT = r'[0-9一二两三四五六七八九十]+'
DELIM = r'\s*[：:，,、]?\s*'
REFERENCE = r'(?:它|他|她|这个|这一个|此|该|当前|刚才那个|选中(?:的)?|选择(?:的)?)(?:节点|结点|对象|方块)?'
ITEM = r'(?:个|项|块|张|条)?(?:新)?'
CREATE = re.compile(
    rf'(?:创建|新建|生成|画出|画|添加|建立|做)(?:一个|一条)?(?:流程图[，,：:]?)?'
    rf'(?:包含)?(?:({COUNT})[个项]?)?(?:新)?(?:节点|结点|步骤)[，,：:\s]*'
    rf'(.+?)[，,。\s]*(?:(?:然后|并且|并|再)?(?:把|将)?(?:它们|这些节点|这几个节点)?'
    rf'(?:按顺序|按次序|依次|一次|顺序|串联)?(?:连接起来|连起来|相连|连接|串起来|串联起来|串联|连成一条线))?')
BEFORE = (rf'(?:请)?(?:在|给)(?P<anchor>{REFERENCE})(?:的)?(?:前面|前边|前方|之前|前)'
          rf'{DELIM}(?:再)?(?:插入|增加|添加|加上|加|放入|放)(?:一{ITEM}|个)?')
INSERT = re.compile(BEFORE + r'(?:叫作|叫做|叫|名为)?(?P<label>.+)')
SHAPES = {
    '圆角矩形': 'rounded_rectangle', '圆角方框': 'rounded_rectangle',
    '长方形': 'rectangle', '矩形': 'rectangle',
    '椭圆形': 'ellipse', '椭圆': 'ellipse', '菱形': 'diamond',
    '圆形': 'circle', '正圆形': 'circle', '正圆': 'circle', '圆': 'circle',
}
SHAPE_PREFIX = (rf'(?:(?P<relative>{BEFORE})|(?:创建|新建|画出|画|插入|增加|添加|加上|加|绘制|生成)'
                rf'(?:一个|个|一张|一枚)?(?:新的?)?)')
SHAPE_COMMAND = re.compile(SHAPE_PREFIX + rf'(?P<shape>{"|".join(SHAPES)})'
                           r'(?:节点|结点|形状|图形)?(?P<tail>.*)')
PURPOSE_SHAPE = re.compile(SHAPE_PREFIX + r'(?:(?:适合|用来|用于|用作)(?P<purpose>[^，,。；;：:！？?!\n\r]{1,64}?)'
                           r'的)?(?:形状|图形)(?P<tail>.*)')
SHAPE_TYPES = tuple(dict.fromkeys(SHAPES.values()))
# The board plans from the current turn. A bare reference to an earlier
# purpose supplies no recoverable role even if the model ventures a guess.
UNBOUND_PURPOSE = re.compile(
    r'(?:(?:刚才|之前|上次|前面|先前)(?:提到|提及|说过|说|讲过|描述过)?的?)?'
    r'(?:[这那](?:一?[个种])?|它|上述)(?:用途|功能|作用|需求|目的|场景|情况)?')
FILL = re.compile(
    r'[，,。；;、：:\s]*(?:(?:然后|并且|并|再|接着)\s*)?'
    r'(?:(?:在|往)?(?:它|该|这个)?(?:形状|图形|节点|结点)?(?:里面|当中|内部|之内|里|内|中|上))?'
    r'(?:的)?[，,\s]*(?:再)?(?:(?:写上|写入|写下|写|填写|填入|填上|填|加上|添加|加入|加|输入|标注为|标注)'
    r'(?:(?:文字|文本|内容)(?:为|是|(?=[：:“「"])))?|(?:文字|文本|内容)(?:为|是))'
    r'\s*[,，:：]?\s*(?P<text>.*)')
QUOTES = {'“': '”', '‘': '’', '「': '」', '『': '』', '"': '"', "'": "'"}
GROUP = re.compile(
    r'(?:把|将)(?:这(?:两|二|2|几|些)个?(?:选中(?:的)?)?(?:节点|结点|对象|方块)?|'
    r'选中(?:的)?(?:这(?:两|二|2|几)个)?(?:节点|结点|对象|方块)|'
    r'(?:它|他|她|这个(?:节点)?)(?:和|跟|与)(?:刚才|记住)(?:记住)?(?:的)?(?:那个|那一个)(?:节点|对象)?)'
    r'(?:一起)?(?:放进|放入|放到|归到|归入|分到|划入|编入|归为|分成|分为|合为|编为|组成|组合成|分组为)'
    r'(.+?)(?:这(?:一|个)|这一组|这个组|这组|一组|组里|组中|组)?')
SIMPLE = {
    'remember': re.compile(r'记住(?:它|(?:这(?:一)?个|当前|此|选中(?:的)?)(?:选中(?:的)?)?(?:节点|结点|对象|方块))'),
    'undo': re.compile(r'撤[销消](?:上一步|上一次(?:操作|编辑)?|刚才的操作|刚才(?:的)?这一步|这一步|一步)?'),
    'save': re.compile(r'(?:请)?保存(?:一下)?(?:当前|这(?:一)?[份个张]|本次)?(?:的)?(?:白板|画布|流程图|绘图|图)?'),
}
SCOPED_PREFIX = re.compile(r'^(?:在)?(?:当前)?(?:白板|画布|Draw)(?:上|里|中)?[，,:：\s]*', re.I)
POLITE = re.compile(r'^(?:(?:请(?:你)?|帮我|麻烦(?:你)?|给我)\s*)+')
TERMINATOR = re.compile(r'[、，,。.!！\s]+$')
INVALID = re.compile(r'[\n\r?？；;]|不要|别再|不用|如果|是否|假设|的话|能否|能不能|怎么|如何|示例|举例|什么意思|而不是|而非|(?:然后|并且|并|再)(?:保存|撤销|记住|删除|打开|新建|创建)')
LABEL_SPLIT = re.compile(r'[、，,；;→]|(?:以及|和|与)')
CHAIN_END = re.compile(r'(?:连起来|连接起来|相连|连接|串起来|串联起来|串联|连成一条线)$')


def clean_label(label):
    return label.strip(' \t“”‘’「」『』"\'，,：:。')


def command_text(question):
    text = TERMINATOR.sub('', question.strip())
    text = POLITE.sub('', text)
    text = SCOPED_PREFIX.sub('', text, count=1)
    return POLITE.sub('', text)


class CommandEvidence(NamedTuple):
    op: str
    labels: list[str]
    segment_count: int | None = None
    shape: str | None = None
    purpose: str | None = None


def shape_evidence(match, *, purpose=None):
    tail = match['tail'].strip()
    label = ''
    if tail:
        fill = FILL.fullmatch(tail)
        if not fill:
            return None
        label = fill['text'].strip()
        close = QUOTES.get(label[:1])
        if close:
            if not label.endswith(close) or close in label[1:-1]:
                return None
            label = label[1:-1]
        elif INVALID.search(label.removeprefix('是否') if purpose is not None else label) or re.search(
                r'[，,。；;：:“”「」『』"！？]|然后|接着|并且|(?:并|再|同时)(?:画|加|插|写|保存|撤销)', label):
            return None
        if not label.strip() or len(label) > 64 or any(not c.isprintable() for c in label):
            return None
    op = 'insert_before' if match['relative'] else 'create_shape'
    if purpose is not None:
        return CommandEvidence(op, [label] if label else [], purpose=purpose)
    return CommandEvidence(op, [label] if label else [], shape=SHAPES[match['shape']])


def evidence(question):
    """Return grounded label spans and admissible operation for a direct command."""
    text = command_text(question)
    if len(text) > 360:
        return None
    described = PURPOSE_SHAPE.fullmatch(text)
    if described:
        purpose = (described['purpose'] or '').strip()
        if (not purpose or re.search(r'如果|假如|假设|不要|的话|然后|接着|能否|能不能|(?:并且|再|并)(?:画|删除|保存|创建|插入)|[“”「」]', purpose)
                or re.match(r'[，,。\s]*(?:然后|接着|再|并且|并|同时)?(?:加|添加)(?:个|一个)', described['tail'])):
            return None
        return shape_evidence(described, purpose=purpose)
    shaped = SHAPE_COMMAND.fullmatch(text)
    if shaped and (not shaped['tail'] or not shaped['relative'] or
            re.match(r'[，,。；;、：:\s]|然后|并|再|接着|在|往|它|里面|内|中|上|写|填|加|输入|添加|标|文字|文本|内容', shaped['tail'])):
        return shape_evidence(shaped)
    if INVALID.search(text):
        return None
    for op, pattern in SIMPLE.items():
        if pattern.fullmatch(text):
            return CommandEvidence(op, [])
    match = INSERT.fullmatch(text)
    if match:
        # Shapes outside the supported catalog must not become literal node
        # names just because ASR dropped the comma before the lettering.
        other_shape = re.match(r'.{1,12}?形(?:节点|结点)?(?P<tail>.+)$', match['label'])
        if other_shape and FILL.fullmatch(other_shape['tail']):
            return None
        label = re.sub(r'(?:的(?:新)?(?:节点|结点)|(?:节点|结点))$', '', match['label'])
        labels, op = [clean_label(label)], 'insert_before'
    else:
        match = GROUP.fullmatch(text)
        if match:
            label = re.sub(r'(?:这一|这个|一)?组(?:里|中)?$', '', match[1])
            labels, op = [clean_label(label)], 'group'
        else:
            match = CREATE.fullmatch(text)
            if not match:
                return None
            count = match[1]
            count = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
                     '六': 6, '七': 7, '八': 8, '九': 9, '十': 10, '十一': 11, '十二': 12}.get(count, count)
            if count is not None:
                count = int(count) if str(count).isdecimal() else 0
            names = re.sub(r'^(?:分别(?:为|是)|分别叫|名为|叫作|叫做)[，,：:\s]*', '', match[2])
            labels = [clean_label(s) for s in LABEL_SPLIT.split(names)]
            linked = bool(CHAIN_END.search(text))
            if (len(labels) > 1 or (count or 0) > 1) and not linked:
                return None
            # ASR can omit all delimiters between spoken names. The model may
            # segment this one span if its labels cover it exactly and in order.
            if count and count > 1 and len(labels) == 1 and linked:
                if count <= 12 and len(labels[0]) <= 256 and not re.search(r'然后|再把|并且|[。！？]', labels[0]):
                    return CommandEvidence('create_chain', labels, count)
                return None
            if count is not None and count != len(labels):
                return None
            op = 'create_chain'
    if not 1 <= len(labels) <= 12 or any(not s or len(s) > 64 or
            re.search(r'然后|再把|并且|[，,。！？：:“”]', s) for s in labels):
        return None
    return CommandEvidence(op, labels)


def plan_request(model, question, ground, selected_count):
    names, segment_count = ground.labels, ground.segment_count
    label_type = {'type': 'string'}
    if names and not segment_count:
        label_type['enum'] = list(dict.fromkeys(names))
    # Keep the grammar small on Qwen 0.6B. The model can decline; validation
    # also checks the operation against the imperative, source order and count.
    expected_count = segment_count or len(names)
    properties = {'op': {'type': 'string', 'enum': list(OPS)},
                            'labels': {'type': 'array', 'items': label_type,
                                       'minItems': expected_count, 'maxItems': expected_count}}
    view = {'本轮请求': question, '选中对象数': selected_count, '名称原文': names}
    instructions = GUIDANCE
    examples = []
    if ground.purpose is not None:
        # Decide only the unknown part. A caption or selection change cannot
        # distract the classifier, and the model cannot rewrite user-supplied text.
        properties = {'shape': {'type': 'string', 'enum': [*SHAPE_TYPES, 'clarify']}}
        view = {'用途': ground.purpose}
        instructions = ('你是流程图设计师。将用户给出的用途分类成一个流程图符号，只输出 JSON。'
                        '如果完全无法理解用途或者指代的用途缺失，选择 clarify。'
                        '常见图符：diamond 菱形用于条件判断与分支；ellipse 椭圆用于开始或结束；'
                        'rectangle 矩形用于操作步骤；circle 小圆用于流程连接点；'
                        'rounded_rectangle 圆角矩形可以表示圆润的活动框。')
        # All requests see the same examples. Only the local model reads
        # their semantic relationship to the user's phrase.
        for role, symbol in [('之前说的那个用途', 'clarify'), ('是否校验成功', 'diamond'),
                             ('执行一次计算', 'rectangle'),
                             ('流程终止', 'ellipse'), ('根据条件分成两条路径', 'diamond')]:
            examples.extend([{'role': 'user', 'content': json.dumps({'用途': role}, ensure_ascii=False)},
                             {'role': 'assistant', 'content': json.dumps({'shape': symbol})}])
    elif ground.shape is not None:
        properties['op']['enum'] = [ground.op, 'none']
        properties['shape'] = {'type': 'string', 'enum': [ground.shape]}
        instructions = ('你为 Draw 白板规划一次明确授权的操作。独立画一个指定形状用 create_shape；'
                        '在当前选中对象前插入指定形状用 insert_before；未授权用 none。'
                        'shape 是指定形状，labels 只逐字抄写形状内的文字；未要求写字时用空数组。')
        view['形状标识'] = ground.shape
    if segment_count:
        view['原文中连续的节点名称数'] = segment_count
    return dict(model=model, messages=[{'role': 'system', 'content': instructions}, *examples,
        {'role': 'user', 'content': json.dumps(view, ensure_ascii=False)}],
        response_format={'type': 'json_schema', 'json_schema': {
            'name': 'draw_command', 'strict': True, 'schema': object_schema(properties)}},
        stream=False, temperature=0, seed=42, max_tokens=180, repeat_penalty=1,
        chat_template_kwargs={'enable_thinking': False})


def decode_plan(result, ground):
    choice = result['choices'][0]
    if choice.get('finish_reason') != 'stop' or choice['message'].get('tool_calls'):
        raise ValueError('incomplete model plan')
    plan = json.loads(choice['message']['content'])
    op, names, segment_count = ground.op, ground.labels, ground.segment_count
    if ground.purpose is not None:
        if not isinstance(plan, dict) or set(plan) != {'shape'}:
            raise ValueError('unexpected purpose plan fields')
        if plan['shape'] == 'clarify' or UNBOUND_PURPOSE.fullmatch(ground.purpose):
            return None
        if plan['shape'] not in SHAPE_TYPES:
            raise ValueError('unsupported shape')
        return dict(op=op, shape=plan['shape'], label=names[0] if names else '')
    fields = {'op', 'labels'} if ground.shape is None else {'op', 'labels', 'shape'}
    if (not isinstance(plan, dict) or set(plan) != fields or plan['op'] != op
            or plan.get('shape') != ground.shape):
        raise ValueError('unsupported plan')
    labels = plan['labels']
    if not isinstance(labels, list) or any(not isinstance(x, str) or not 0 < len(x) <= 64 for x in labels):
        raise ValueError('invalid label')
    if segment_count:
        if len(labels) != segment_count or ''.join(labels) != names[0]:
            raise ValueError('incomplete source labels')
    elif labels != names:
        raise ValueError('labels differ from user request')
    command = {'op': op}
    if ground.shape is not None:
        command.update(shape=ground.shape, label=labels[0] if labels else '')
    elif op == 'create_chain':
        command['labels'] = labels
    elif op in ('group', 'insert_before'):
        command['label'] = labels[0]
    return command


def board_call(method, command=None):
    timeout = 30 if method == 'Apply' else 5
    args = ['busctl', '--user', '--json=short', '--auto-start=no', f'--timeout={timeout}s', 'call',
            SERVICE, '/org/okrva/Whiteboard', SERVICE, method]
    if command is not None:
        args.extend(['s', json.dumps(command, ensure_ascii=False, separators=(',', ':'))])
    result = subprocess.run(args, check=True, capture_output=True, timeout=timeout + 2)
    reply = json.loads(result.stdout)
    if reply['type'] != 's' or len(reply['data']) != 1:
        raise ValueError('invalid D-Bus reply')
    return json.loads(reply['data'][0])


def snapshot(state):
    session, rev, ids = state['session_id'], state['revision'], state['selected_ids']
    if (not isinstance(session, str) or not session or type(rev) is not int or rev < 0
            or not isinstance(ids, list) or not all(isinstance(x, str) and x for x in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('invalid selection snapshot')
    return dict(session_id=session, revision=rev, selected_ids=ids)


def answer(message):
    return {'route': ROUTE, 'content': message}


class WhiteboardWorkflow:
    def __init__(self):
        self.lock = threading.Lock()
        self.receipts = {}

    def handle(self, body, model, infer, cancelled=lambda: False):
        try:
            value = json.loads(body)
            if value.get('tool_choice') not in (None, 'auto') or value.get('response_format'):
                return None
            messages = value['messages']
            if messages[-1]['role'] != 'user':
                return None
            content = messages[-1]['content']
            reference = parse_reference(content)
            question = reference['question'] if reference else _system_command_text(content)
            ground = evidence(question) if question else None
            if not ground:
                return None
            history = [m for m in messages if m['role'] != 'system']
            key = hashlib.sha256(json.dumps(history, sort_keys=True, ensure_ascii=False).encode()).digest()
        except (TypeError, ValueError, AttributeError, KeyError, IndexError):
            return None
        # A lost Draw → small-K focus handoff must not turn a direct node
        # insertion into ordinary chat. Generic editing in other apps stays eligible.
        insert = INSERT.fullmatch(command_text(question)) if ground.op == 'insert_before' else None
        needs_board = '白板' in question or (insert is not None and
            (insert['anchor'].endswith(('节点', '结点')) or insert['label'].endswith(('节点', '结点'))))
        try:
            state = board_call('GetState')
            if state.get('voice_active') is not True:
                return answer('请先切换到要编辑的 Draw 白板。') if needs_board else None
            before = snapshot(state)
        except (OSError, subprocess.SubprocessError, TypeError, ValueError, KeyError, IndexError, AttributeError):
            return answer('请先打开要编辑的 Draw 白板。') if needs_board else None
        # Concurrent/retried requests carry the same timestamped Gateway turn
        # and history. Reserve before planning; never retransmit an uncertain Apply.
        with self.lock:
            now = time.monotonic()
            self.receipts = {k: v for k, v in self.receipts.items() if v[0] > now}
            if key in self.receipts:
                return self.receipts[key][1]
            if len(self.receipts) >= 256:
                return answer('白板请求较多，请稍后再试。')
            self.receipts[key] = (now + 600, answer('这条白板请求正在处理。'))
        result = answer('白板操作未获确认，请检查当前画布。')
        try:
            count = len(before['selected_ids'])
            if ground.op in ('insert_before', 'remember') and count != 1:
                result = answer('请在 Draw 中先选中一个节点。')
            elif ground.op == 'group' and count < 2:
                result = answer('请先选中两个节点，或记住一个节点后再选择另一个。')
            else:
                if cancelled():
                    raise ConnectionResetError('Whiteboard client disconnected')
                command = decode_plan(infer(plan_request(model, question, ground, count)), ground)
                if cancelled():
                    raise ConnectionResetError('Whiteboard client disconnected')
                if command is None:
                    result = answer('请再说明一下这个形状在流程里要表示什么。')
                    return result
                reply = board_call('Apply', dict(command, **before))
                message = reply.get('message') or reply.get('error')
                if reply.get('ok') is True:
                    after = snapshot(reply['state'])
                    if (after['session_id'] != before['session_id'] or after['revision'] < before['revision']
                            or not isinstance(message, str) or not message.strip()
                            or (command['op'] == 'save' and not reply.get('path'))):
                        raise ValueError('unconfirmed Draw result')
                    result = answer(message)
                else:
                    result = answer(message if isinstance(message, str) and message else
                                    '未执行白板操作，请重新确认当前选区。')
        except (ValueError, KeyError, IndexError, AttributeError, TypeError, OSError, subprocess.SubprocessError) as exc:
            LOG.warning('Draw command was not confirmed (%s)', type(exc).__name__)
        finally:
            with self.lock:
                self.receipts[key] = (time.monotonic() + 600, result)
        return result
