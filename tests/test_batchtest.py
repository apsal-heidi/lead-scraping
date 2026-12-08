import json

from lead_scraper import batchtest


def test_jsonl_line():
    d = json.loads(batchtest.jsonl_line('L1', {'model': 'm', 'input': 'x'}))
    assert d == {'custom_id': 'L1', 'method': 'POST', 'url': '/v1/responses', 'body': {'model': 'm', 'input': 'x'}}


def _line(results, calls=2, status_code=200):
    out = [{'type': 'web_search_call', 'action': {'type': 'search', 'queries': ['q'],
                                                  'sources': [{'url': 'https://a.de/x'}]}}] * calls
    out.append({'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps({'results': results})}]})
    return {'custom_id': 'L1', 'response': {'status_code': status_code, 'body': {
        'status': 'completed', 'output': out, 'usage': {'input_tokens': 1000, 'output_tokens': 200}}}}


def test_parse_ok():
    r = batchtest.parse_output_line(_line([{'url': 'https://a.de/x', 'kpis': [1], 'why': 'w'}]))
    assert r['ok'] and r['urls'] == 1 and r['web_search_calls'] == 2 and r['input_tokens'] == 1000


def test_parse_error():
    r = batchtest.parse_output_line({'custom_id': 'L2', 'response': {'status_code': 400, 'body': {
        'error': {'message': 'web_search not supported'}}}})
    assert not r['ok'] and 'not supported' in r['error']


def test_cost_half_tokens_full_search():
    c = batchtest.batch_cost('gpt-5.4-mini', 1_000_000, 0, 3)
    assert abs(c - (0.75 * 0.5 + 0.03)) < 1e-9
