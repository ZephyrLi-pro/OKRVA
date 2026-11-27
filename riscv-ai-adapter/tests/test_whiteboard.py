import contextlib
import copy
import io
import json
import threading
import unittest
import urllib.request
from unittest.mock import Mock, patch

from riscv_ai_adapter.backends import UpstreamResponse, _SMALL_K_VOICE_FORMAT_PREFIX as VOICE
from riscv_ai_adapter.config import AdapterConfig, BackendConfig, ServerConfig
from riscv_ai_adapter.reference_context import HEADER, QUESTION
from riscv_ai_adapter.server import make_server
from riscv_ai_adapter.whiteboard import WhiteboardWorkflow, board_call

CHAIN = '创建三个节点：语音识别、模型推理、系统执行，把它们依次连起来。'
INSERT = '在它前面加一个缓存。'
GROUP = '把这两个放进端侧处理这一组。'
STAMP = '[2026-11-23 16:29:32 +08:00] '


def request(text, history=(), **opts):
    value = dict(model='qwen-local', messages=[*history, {'role': 'user', 'content': text}], **opts)
    return json.dumps(value, ensure_ascii=False).encode()


def generated(op, labels, **fields):
    content = json.dumps(dict(op=op, labels=labels, **fields), ensure_ascii=False)
    return {'choices': [{'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': content}}]}


def purpose_reply(shape):
    return {'choices': [{'finish_reason': 'stop', 'message': {'role': 'assistant',
                         'content': json.dumps({'shape': shape})}}]}


class Board:
    def __init__(self):
        self.state = dict(session_id='document-1', revision=5, selected_ids=['node-1'], voice_active=True)
        self.applied = []

    def call(self, method, cmd=None):
        if method == 'GetState':
            return copy.deepcopy(self.state)
        if any(self.state[k] != cmd[k] for k in ('session_id', 'revision', 'selected_ids')):
            return dict(ok=False, error='选中对象已改变')
        self.applied.append(dict(cmd))
        self.state['revision'] += 1
        return dict(ok=True, message='Draw 实际回读', path='/desktop/saved.odg', state=copy.deepcopy(self.state))


class WhiteboardTests(unittest.TestCase):
    def setUp(self):
        self.board = Board()
        self.planner = WhiteboardWorkflow()
        self.bus = self.enterContext(patch('riscv_ai_adapter.whiteboard.board_call', side_effect=self.board.call))

    def test_gateway_http_and_voice_stream_use_private_model_and_real_snapshot(self):
        backend = BackendConfig('k1', 'chat', 'http://127.0.0.1:1', models=('qwen-local',),
            upstream_model='Qwen3-0.6B', semantic_system_planner=True, grounded_system_planner=True)
        server = make_server(AdapterConfig(ServerConfig(port=0), (backend,), {}))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        seen = []

        @contextlib.contextmanager
        def model(backend, body, *args, **kwargs):
            value = json.loads(body)
            self.assertEqual(value['model'], 'Qwen3-0.6B')
            self.assertFalse(value['stream'])
            self.assertNotIn('tools', value)
            self.assertEqual(value['response_format']['json_schema']['name'], 'draw_command')
            self.assertNotIn('UNTRUSTED_HISTORY', str(value))
            seen.append(value)
            data = json.dumps(generated('insert_before', ['缓存'])).encode()
            yield UpstreamResponse(200, {}, io.BytesIO(data))

        try:
            with patch.object(server.registry, 'open', model):
                for stream, text in [(True, STAMP + VOICE + INSERT), (False, INSERT)]:
                    body = request(text, history=[{'role': 'assistant', 'content': 'UNTRUSTED_HISTORY'}], stream=stream)
                    post = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/v1/chat/completions',
                        body, headers={'Content-Type': 'application/json'})
                    with urllib.request.urlopen(post, timeout=4) as response:
                        reply = response.read().decode()
                    self.assertIn('Draw 实际回读', reply)
                    self.assertIn('model-whiteboard', reply)
                    self.assertEqual('[DONE]' in reply, stream)
                self.assertEqual(len(seen), 2)
                self.assertEqual(self.board.applied[0], dict(op='insert_before', label='缓存',
                    session_id='document-1', revision=5, selected_ids=['node-1']))
        finally:
            server.shutdown()
            server.server_close()
            worker.join(3)

    def test_all_commands_and_readback(self):
        for text, op, labels, selected in [
            (CHAIN, 'create_chain', ['语音识别', '模型推理', '系统执行'], []),
            (GROUP, 'group', ['端侧处理'], ['first', 'next']),
            ('记住此节点', 'remember', [], ['first']),
            ('创建三个节点，语音识别、模型推理、系统执行，把它们一次连起来。',
             'create_chain', ['语音识别', '模型推理', '系统执行'], []),
            ('把这两个放进端侧处理这组。', 'group', ['端侧处理'], ['first', 'next']),
            ('记住这个节点，。', 'remember', [], ['first']),
            ('把他和刚才那个分到端侧处理组。', 'group', ['端侧处理'], ['first', 'next']),
            ('把它和刚才那个分到采集组', 'group', ['采集'], ['first', 'next']),
            ('撤销上一步', 'undo', [], []),
            ('请保存一下当前白板', 'save', [], [])]:
            with self.subTest(text=text):
                self.board.state['selected_ids'] = selected
                infer = Mock(return_value=generated(op, labels))
                reply = self.planner.handle(request(text), 'small', infer)
                self.assertEqual(reply['content'], 'Draw 实际回读')
                self.assertEqual(self.board.applied[-1]['op'], op)
                self.assertEqual(self.board.applied[-1]['selected_ids'], selected)
                infer.assert_called_once()

    def test_shape_plans_bind_real_shape_and_verbatim_text(self):
        for text, op, shape, label in [
                ('添加一个菱形并在形状里加“校验结果”', 'create_shape', 'diamond', '校验结果'),
                ('添加一个菱形并在形状里加校验结果', 'create_shape', 'diamond', '校验结果'),
                ('增加个矩形，里面写上，开始。', 'create_shape', 'rectangle', '开始'),
                ('画个圆形写上“开始”', 'create_shape', 'circle', '开始'),
                ('画个圆写上“是否通过？”', 'create_shape', 'circle', '是否通过？'),
                ('请在白板上画一个长方形，里面写上“怎么做”。', 'create_shape', 'rectangle', '怎么做'),
                ('绘制一个正圆，内容是“打开设置然后保存”', 'create_shape', 'circle', '打开设置然后保存'),
                ('新建个圆角矩形，填入文字：完成', 'create_shape', 'rounded_rectangle', '完成'),
                ('画个圆角方框', 'create_shape', 'rounded_rectangle', ''),
                ('画一个椭圆形，内容是结束', 'create_shape', 'ellipse', '结束'),
                ('在它前面加个菱形，里面写权限检查。', 'insert_before', 'diamond', '权限检查'),
                ('请在这个节点前面插入一个矩形并写入模块 A', 'insert_before', 'rectangle', '模块 A'),
                ('在它前面加个椭圆', 'insert_before', 'ellipse', '')]:
            with self.subTest(text=text):
                self.board.state['selected_ids'] = ['target'] if op == 'insert_before' else []
                infer = Mock(return_value=generated(op, [label] if label else [], shape=shape))
                reply = self.planner.handle(request(STAMP + VOICE + text), 'small', infer)
                self.assertEqual(reply['content'], 'Draw 实际回读')
                infer.assert_called_once()
                schema = infer.call_args.args[0]['response_format']['json_schema']['schema']
                self.assertIn('shape', schema['required'])
                self.assertEqual(schema['properties']['shape']['enum'], [shape])
                self.assertEqual(self.board.applied[-1]['op'], op)
                self.assertEqual(self.board.applied[-1]['shape'], shape)
                self.assertEqual(self.board.applied[-1]['label'], label)

    def test_user_delegates_symbol_but_retains_control_of_edit_and_text(self):
        for text, purpose, expected_op, label, chosen in [
                ('画个适合做判断的形状', '做判断', 'create_shape', '', 'diamond'),
                ('画个用来表示开始的形状，里面写任务启动', '表示开始', 'create_shape', '任务启动', 'ellipse'),
                ('画个适合做判断的形状，里面写是否通过', '做判断', 'create_shape', '是否通过', 'diamond'),
                ('在它前面加个适合做判断的形状，里面写是否通过', '做判断', 'insert_before', '是否通过', 'circle')]:
            with self.subTest(text=text):
                infer = Mock(return_value=purpose_reply(chosen))
                answer = self.planner.handle(request(STAMP + VOICE + text), 'small', infer)
                self.assertEqual(answer['content'], 'Draw 实际回读')
                infer.assert_called_once()
                prompt = infer.call_args.args[0]
                self.assertEqual(json.loads(prompt['messages'][-1]['content']), {'用途': purpose})
                schema = prompt['response_format']['json_schema']['schema']
                self.assertEqual(set(schema['properties']), {'shape'})
                self.assertEqual(set(schema['properties']['shape']['enum']),
                                 {'diamond', 'rectangle', 'rounded_rectangle', 'ellipse', 'circle', 'clarify'})
                self.assertEqual((self.board.applied[-1]['op'], self.board.applied[-1]['shape'],
                                  self.board.applied[-1]['label']), (expected_op, chosen, label))

    def test_purpose_classifier_may_decline_and_cannot_edit_any_other_fields(self):
        unclear = self.planner.handle(request('画个适合那个用途的形状'), 'small',
                                      Mock(return_value=purpose_reply('clarify')))
        self.assertIn('说明', unclear['content'])
        guessed = self.planner.handle(request('画一个适合之前提到的那个用途的形状。'), 'small',
                                      Mock(return_value=purpose_reply('ellipse')))
        self.assertIn('说明', guessed['content'])
        for shape in ['triangle', None]:
            reply = self.planner.handle(request('画个用于处理的图形',
                history=[{'role': 'assistant', 'content': str(shape)}]), 'small', Mock(return_value=purpose_reply(shape)))
            self.assertIn('未获确认', reply['content'])
        self.assertIn('未获确认', self.planner.handle(request('画个适合做判断的形状'), 'small',
            Mock(return_value=generated('save', ['改写了的文字'], shape='circle')))['content'])
        for text in ['什么形状适合做判断？', '画个适合做判断的形状好吗？', '如果合适就画个适合做判断的形状',
                     '画个适合做判断的形状然后保存', '画个适合做判断的形状并加一个椭圆',
                     '画个适合做判断的形状，里面写是否通过，然后删除它', '画个形状，里面写是否通过',
                     '在它前面加个形状里面写是否通过', '画个形状']:
            self.assertIsNone(self.planner.handle(request(text), 'small', Mock()), text)
        self.board.state['selected_ids'] = []
        infer = Mock()
        self.assertIn('选中一个', self.planner.handle(request('在它前面加个适合做判断的形状'), 'small', infer)['content'])
        infer.assert_not_called()
        self.assertFalse(self.board.applied)

    def test_shape_must_be_requested_and_model_must_confirm_both_arguments(self):
        command = '在它前面加个菱形，里面写权限检查'
        for i, model in enumerate([generated('insert_before', ['检查'], shape='diamond'),
                generated('create_shape', ['权限检查'], shape='diamond'),
                generated('insert_before', ['权限检查'], shape='circle'),
                generated('insert_before', ['权限检查']),
                generated('insert_before', ['权限检查'], shape='diamond', extra=True)]):
            history = [{'role': 'assistant', 'content': str(i)}]
            reply = self.planner.handle(request(command, history), 'small', Mock(return_value=model))
            self.assertIn('未获确认', reply['content'])
        self.assertIn('未获确认', self.planner.handle(request(INSERT), 'small',
            Mock(return_value=generated('insert_before', ['缓存'], shape='circle')))['content'])
        for text in ['能不能画个圆形', '不要画个圆形写上开始', '画个菱形写上“校验”然后保存',
                     '在它前面加个菱形里面写“校验”然后保存', '画个圆形写上开始并画个菱形',
                     '在它前面加个三角形里面写权限检查', '在它前面加个菱形里面写', '画个圆形写上']:
            self.assertIsNone(self.planner.handle(request(text), 'small', Mock()), text)
        self.assertFalse(self.board.applied)

    def test_only_latest_authorized_request_is_used(self):
        frame = VOICE + HEADER + json.dumps({'reference_text': CHAIN}) + QUESTION + '解释这个例子'
        cases = [request('明天天气怎么样'), request('把音量调大一点'), request('不要' + INSERT),
                 request('翻译：' + GROUP), request('“' + CHAIN + '”'), request(frame),
                 request(INSERT, tool_choice='none'), request(INSERT, response_format={'type': 'json_object'}),
                 request('在它前面加一个缓存然后保存白板'),
                 json.dumps({'messages':[{'role':'user','content': INSERT}, {'role':'tool','content':'{}'}]}).encode()]
        for body in cases:
            self.assertIsNone(self.planner.handle(body, 'small', Mock()))
        self.bus.assert_not_called()
        real = VOICE + HEADER + json.dumps({'reference_text': CHAIN}) + QUESTION + INSERT
        infer = Mock(return_value=generated('insert_before', ['缓存']))
        self.assertEqual(self.planner.handle(request(real), 'small', infer)['content'], 'Draw 实际回读')
        self.assertNotIn('系统执行', str(infer.call_args))

    def test_selection_and_focus_gate_and_stale_result(self):
        infer = Mock()
        self.board.state['voice_active'] = False
        self.assertIsNone(self.planner.handle(request(INSERT), 'small', infer))
        self.assertIn('切换', self.planner.handle(request('保存白板'), 'small', infer)['content'])
        self.board.state['voice_active'] = True
        self.board.state['selected_ids'] = []
        self.assertIn('选中一个', self.planner.handle(request(INSERT), 'small', infer)['content'])
        infer.assert_not_called()
        self.board.state['selected_ids'] = ['first']

        def move_selection(_):
            self.board.state['selected_ids'] = ['next']
            return generated('insert_before', ['缓存'])

        reply = self.planner.handle(request(STAMP + INSERT), 'small', move_selection)
        self.assertIn('已改变', reply['content'])
        self.assertFalse(self.board.applied)

    def test_inactive_board_claims_only_explicit_relative_node_insertions(self):
        self.board.state['voice_active'] = False
        infer = Mock()
        for text in ['在它前面加一个缓存节点。', '请在这个结点之前插入缓存。']:
            reply = self.planner.handle(request(STAMP + VOICE + text), 'small', infer)
            self.assertEqual(reply['route'], 'model-whiteboard')
            self.assertIn('切换', reply['content'])
        for text in ['保存', '撤销上一步', '在它前面加一个缓存', '在它前面添加一个节点说明段落',
                     '请解释在它前面加一个缓存节点是什么意思', '不要在它前面加一个缓存节点']:
            self.assertIsNone(self.planner.handle(request(text), 'small', infer), text)
        self.bus.side_effect = FileNotFoundError()
        self.assertIn('打开', self.planner.handle(request('在它前面加一个缓存节点。'), 'small', infer)['content'])
        self.assertIsNone(self.planner.handle(request('保存'), 'small', infer))
        infer.assert_not_called()
        self.assertTrue(all(call.args == ('GetState',) for call in self.bus.call_args_list))

    def test_invalid_or_cancelled_model_plan_never_applies(self):
        self.assertIn('未获确认', self.planner.handle(request(CHAIN), 'small',
            lambda _: generated('create_chain', ['语音识别', '换成它', '系统执行']))['content'])
        self.assertIn('未获确认', self.planner.handle(request(STAMP + CHAIN), 'small',
            lambda _: generated('save', []))['content'])
        self.planner.handle(request(INSERT), 'small', lambda _: generated('insert_before', ['缓存']),
                            Mock(side_effect=[False, True]))
        self.assertFalse(self.board.applied)

    def test_duplicate_transport_request_and_new_turn(self):
        infer = Mock(return_value=generated('insert_before', ['缓存']))
        first = request(STAMP + VOICE + INSERT)
        answer = self.planner.handle(first, 'small', infer)
        self.assertEqual(answer, self.planner.handle(first, 'small', infer))
        self.board.state['session_id'] = 'different-draw'
        self.assertEqual(answer, self.planner.handle(first, 'small', infer))
        self.assertEqual(len(self.board.applied), 1)
        history = json.loads(first)['messages'] + [{'role':'assistant', 'content': answer['content']}]
        self.planner.handle(request(STAMP + VOICE + INSERT, history), 'small', infer)
        self.assertEqual(len(self.board.applied), 2)

    def test_lost_apply_response_is_not_retried(self):
        def flaky(method, command=None):
            value = self.board.call(method, command)
            if method == 'Apply':
                raise TimeoutError
            return value
        self.bus.side_effect = flaky
        infer = Mock(return_value=generated('undo', []))
        body = request('撤销')
        for _ in range(2):
            answer = self.planner.handle(body, 'small', infer)
            self.assertIn('未获确认', answer['content'])
        self.assertEqual(len(self.board.applied), 1)
        infer.assert_called_once()

    def test_bus_wire_preserves_utf8_as_one_argv(self):
        payload = {'op': 'group', 'label': '端侧 处理'}
        result = {'ok': True, 'message': '执行成功'}
        raw = json.dumps({'type': 's', 'data': [json.dumps(result)]}).encode()
        with patch('riscv_ai_adapter.whiteboard.subprocess.run', return_value=Mock(stdout=raw)) as run:
            self.assertEqual(board_call('Apply', payload), result)
        argv = run.call_args.args[0]
        self.assertEqual(argv[-3:-1], ['Apply', 's'])
        self.assertEqual(json.loads(argv[-1]), payload)
        self.assertIn('--auto-start=no', argv)
