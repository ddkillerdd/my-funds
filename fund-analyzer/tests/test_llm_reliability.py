"""纯合成模型可靠性测试，不访问外部服务。"""
import json
import logging

import httpx
import pytest

from engine import llm_client
from engine.llm_client import LLMClient, LLMConfig, parse_json_response


# 通过内存HTTP传输构建客户端，替代真实网络和等待。
def make_client(monkeypatch, responses, retries=0, fallbacks=None):
    seen, sleeps = [], []
    scripted = iter(responses)

    # 每次只返回一个预设的虚构响应。
    def handle(request):
        seen.append(json.loads(request.content))
        status, body = next(scripted)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(llm_client.time, 'sleep', sleeps.append)
    config = LLMConfig(api_base='http://127.0.0.1:1/v1', api_key='synthetic-key',
                       primary_model='synthetic-main', fallback_models=fallbacks or ['synthetic-main'],
                       max_retries_per_model=retries)
    return LLMClient(config, http_client=httpx.Client(transport=httpx.MockTransport(handle))), seen, sleeps


# 构造正式回答格式的虚构响应。
def completion(content, **extra):
    finish_reason = extra.pop('finish_reason', None)
    choice = {'message': {'content': content, **extra}}
    if finish_reason is not None:
        choice['finish_reason'] = finish_reason
    return {'choices': [choice]}


# JSON模式不得突破配置的零次重试。
def test_json_mode_has_no_hidden_retries(monkeypatch):
    client, seen, sleeps = make_client(monkeypatch, [(200, completion('invalid'))] * 4)
    with pytest.raises(RuntimeError):
        client.call('合成输入', json_mode=True)
    assert len(seen) == 1 and sleeps == []
    assert client.failure_count == 1


# 瞬时错误只按配置重试一次，恢复时不误报最终失败。
def test_configured_retry_can_recover(monkeypatch):
    client, seen, sleeps = make_client(monkeypatch, [(503, {}), (200, completion('{"ok":true}'))], retries=1)
    assert json.loads(client.call('合成输入', json_mode=True)) == {'ok': True}
    assert len(seen) == 2 and sleeps == [2] and client.failure_count == 0


# 无效凭据不能靠重复请求或切换模型来解决。
@pytest.mark.parametrize('status', [401, 403])
def test_auth_failure_stops_without_retry(monkeypatch, status):
    client, seen, sleeps = make_client(monkeypatch, [(status, {})] * 8, retries=1, fallbacks=['synthetic-backup'])
    with pytest.raises(RuntimeError):
        client.call('合成输入', json_mode=True)
    assert len(seen) == 1 and sleeps == []


# 上游正文不应进入日志或最终异常。
@pytest.mark.parametrize('response', [(200, completion('PRIVATE_SENTINEL')), (500, {'error': 'PRIVATE_SENTINEL'})])
def test_error_does_not_echo_response(monkeypatch, caplog, response):
    client, _, _ = make_client(monkeypatch, [response] * 4)
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as error:
        client.call('合成输入', json_mode=True)
    assert 'PRIVATE_SENTINEL' not in caplog.text + str(error.value)


# 包装文字中的JSON必须遵守字符串边界而不是直接数括号。
@pytest.mark.parametrize('claim', ['文字 } 仍在字符串内', '文字 { 仍在字符串内', '引号 " 后的 }'])
def test_json_extraction_respects_quoted_braces(claim):
    value = {'claim': claim, 'confidence': 0.7}
    assert parse_json_response('结果：' + json.dumps(value, ensure_ascii=False) + '结束') == value


# 无效代码块不应遮住后面合法的JSON对象。
def test_non_object_fence_does_not_hide_valid_object():
    assert parse_json_response('```json\n[1,2]\n```\n{"ok":true}') == {'ok': True}


# 思考内容不能升级为结构化正式回答。
def test_reasoning_only_is_rejected_in_json_mode(monkeypatch):
    client, seen, _ = make_client(monkeypatch, [(200, completion(None, reasoning_content='{"ok":true}'))] * 4)
    with pytest.raises(RuntimeError):
        client.call('合成输入', json_mode=True)
    assert len(seen) == 1


# 非结构化兼容调用保留原有行为。
def test_non_json_reasoning_compatibility(monkeypatch):
    client, _, _ = make_client(monkeypatch, [(200, completion(None, reasoning_content='合成解释'))])
    assert client.call('合成输入') == '合成解释'


# 重复备用模型不得放大尝试次数。
def test_duplicate_models_are_not_repeated(monkeypatch):
    client, seen, _ = make_client(monkeypatch, [(503, {})] * 8, fallbacks=['synthetic-backup'] * 2)
    with pytest.raises(RuntimeError):
        client.call('合成输入')
    assert [item['model'] for item in seen] == ['synthetic-main', 'synthetic-backup']


# 无效重试预算在构造阶段拒绝，不能产生不受控请求。
@pytest.mark.parametrize('retries', [-1, True, 1.5])
def test_invalid_retry_budget_is_rejected(retries):
    with pytest.raises(ValueError, match='非负整数'):
        LLMConfig(api_base='http://127.0.0.1:1/v1', api_key='synthetic-key', max_retries_per_model=retries)


# 单个模型不支持请求时仍可尝试明确配置的另一模型，但不重复相同错误。
def test_model_specific_bad_request_can_use_configured_fallback(monkeypatch):
    client, seen, sleeps = make_client(monkeypatch, [(400, {}), (200, completion('{"ok":true}'))],
                                       retries=1, fallbacks=['synthetic-backup'])
    assert json.loads(client.call('合成输入', json_mode=True)) == {'ok': True}
    assert [item['model'] for item in seen] == ['synthetic-main', 'synthetic-backup']
    assert sleeps == [] and client.fallback_count == 1


# 显式截断时，允许 cross_val 在已配置重试内扩大一次输出预算。
def test_cross_val_length_retry_raises_budget_once(monkeypatch):
    truncated = completion('{"ok":true}', finish_reason='length')
    valid = completion('{"ok":true}', finish_reason='stop')
    client, seen, sleeps = make_client(monkeypatch, [(200, truncated), (200, valid)], retries=1)

    assert json.loads(client.call('合成输入', max_tokens=3072, step_label='cross_val', json_mode=True)) == {'ok': True}
    assert [item['max_tokens'] for item in seen] == [3072, 6144]
    assert sleeps == [2]


# debate 角色只有长度或用量证明耗尽时才扩大预算。
@pytest.mark.parametrize('body,raise_budget', [
    (completion(None, reasoning_content='DRAFT', finish_reason='length'), True),
    ({'choices': [{'message': {'content': None, 'reasoning_content': 'DRAFT'}, 'finish_reason': 'stop'}],
     'usage': {'completion_tokens': 3072}}, True),
    (completion(None, reasoning_content='DRAFT', finish_reason='stop'), False),
])
def test_debate_retry_budget_requires_exhaustion_evidence(monkeypatch, body, raise_budget):
    valid = completion('{"ok":true}', finish_reason='stop')
    client, seen, _ = make_client(monkeypatch, [(200, body), (200, valid)], retries=1)
    assert json.loads(client.call('合成输入', max_tokens=3072, step_label='debate_SYN', json_mode=True)) == {'ok': True}
    assert [item['max_tokens'] for item in seen] == [3072, 6144 if raise_budget else 3072]


# 只有指定角色且存在明确耗尽证据时才扩大预算。
@pytest.mark.parametrize('step_label', ['trend', 'debate'])
def test_length_retry_does_not_raise_budget_for_other_roles(monkeypatch, step_label):
    responses = [(200, completion('{"ok":true}', finish_reason='length'))] * 2
    client, seen, _ = make_client(monkeypatch, responses, retries=1)
    with pytest.raises(RuntimeError):
        client.call('合成输入', max_tokens=3072, step_label=step_label, json_mode=True)
    assert [item['max_tokens'] for item in seen] == [3072, 3072]


# 被截断的 JSON 即使可解析，也不能当作完成结果。
def test_truncated_complete_json_is_rejected_without_retry(monkeypatch):
    client, seen, _ = make_client(monkeypatch, [(200, completion('{"ok":true}', finish_reason='length'))])
    with pytest.raises(RuntimeError):
        client.call('合成输入', max_tokens=3072, step_label='cross_val', json_mode=True)
    assert len(seen) == 1


# choices 缺失、内容为空或只有推理草稿均拒绝，诊断不含响应文本。
@pytest.mark.parametrize('body', [
    {},
    {'choices': [{'message': {'content': ''}}]},
    completion(None, reasoning_content='DRAFT_SENTINEL'),
])
def test_structured_empty_responses_are_rejected_and_redacted(monkeypatch, caplog, body):
    client, _, _ = make_client(monkeypatch, [(200, body)])
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as error:
        client.call('合成输入', json_mode=True)
    assert 'DRAFT_SENTINEL' not in caplog.text + str(error.value)
    assert 'choices_missing' in caplog.text or 'content_missing' in caplog.text or 'reasoning_only' in caplog.text


# content_filter 及非正常终止原因拒绝；任意上游结束文本必须隐藏。
@pytest.mark.parametrize('reason', ['content_filter', 'vendor_private_reason'])
def test_non_normal_finish_is_rejected_redacted(monkeypatch, caplog, reason):
    client, _, _ = make_client(monkeypatch, [(200, completion('{"ok":true}', finish_reason=reason))])
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        client.call('合成输入', json_mode=True)
    if reason == 'vendor_private_reason':
        assert reason not in caplog.text


# 被过滤的推理满额响应不能触发预算升高。
def test_content_filter_with_full_reasoning_does_not_raise_budget(monkeypatch):
    body = {'choices': [{'message': {'content': None, 'reasoning_content': 'DRAFT_SENTINEL'},
                        'finish_reason': 'content_filter'}],
            'usage': {'completion_tokens': 3072}}
    client, seen, _ = make_client(monkeypatch, [(200, body)] * 2, retries=1)
    with pytest.raises(RuntimeError):
        client.call('合成输入', max_tokens=3072, step_label='cross_val', json_mode=True)
    assert [item['max_tokens'] for item in seen] == [3072, 3072]


# 畸形 choices、非文本 content、空白 content 与非字符串结束原因安全失败。
@pytest.mark.parametrize('body', [
    {'choices': {}},
    {'choices': [{'message': {'content': {'private': 'sentinel'}}}]},
    completion('   '),
    {'choices': [{'message': {'content': '{"ok":true}'}, 'finish_reason': {'raw': 'sentinel'}}]},
])
def test_malformed_envelope_is_rejected(monkeypatch, body):
    client, _, _ = make_client(monkeypatch, [(200, body)])
    with pytest.raises(RuntimeError):
        client.call('合成输入', json_mode=True)


# 认证失败保留自定义异常类型，供外层可靠识别。
@pytest.mark.parametrize('status', [401, 403])
def test_auth_failure_has_distinct_runtime_error_type(monkeypatch, status):
    from engine.llm_client import LLMAuthenticationError
    client, _, _ = make_client(monkeypatch, [(status, {})], retries=1)
    with pytest.raises(LLMAuthenticationError):
        client.call('合成输入', json_mode=True)
