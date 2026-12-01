"""规则提取：路径型上游模型 /models/..."""

from __future__ import annotations

import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from lib.rule_extractor import extract_by_rules  # noqa: E402
from lib.channel_extractor import extract_channels  # noqa: E402


SAMPLE = """
biz-agent-platform-uat-glm-5.2
openai
sk-testkey1
/models/GLM-5.2-FP8
http://111.127.53.163:8000
"""


def test_path_model_openai_block():
    fields = extract_by_rules(SAMPLE)
    assert fields.missing_fields() == []
    assert fields.name == "biz-agent-platform-uat-glm-5.2"
    assert fields.type_label == "OpenAI"
    assert fields.upstream_model == "/models/GLM-5.2-FP8"
    assert fields.base_url == "http://111.127.53.163:8000"
    assert fields.api_key == "sk-testkey1"
    assert fields.model == "biz-agent-platform-uat-glm-5.2"


def test_path_model_without_leading_slash():
    text = SAMPLE.replace("/models/GLM-5.2-FP8", "models/GLM-5.2-FP8")
    fields = extract_by_rules(text)
    assert fields.upstream_model == "/models/GLM-5.2-FP8"


def test_gpustack_openai_block_with_escaped_copy_text():
    text = (
        "bxz-uat-deepseek-v4.1-flash-test-fyh\\\n"
        "OpenAI\\\n"
        "https\\://pharmaron.r2ai.com.cn/v1\\\n"
        "deepseek-v4.1-flash-1017-prod\\\n"
        "gpustack_83f8bd657a4549fb_a081b4e1ca61871ea7dfa96d84143c34"
    )
    result = extract_channels(text, use_llm=False)
    assert result.success, result.message
    assert result.count == 1
    fields = result.fields
    assert fields.name == "bxz-uat-deepseek-v4.1-flash-test-fyh"
    assert fields.group == "bxz-uat-deepseek-v4.1-flash-test"
    assert fields.type_label == "OpenAI"
    assert fields.base_url == "https://pharmaron.r2ai.com.cn/v1"
    assert fields.upstream_model == "deepseek-v4.1-flash-1017-prod"
    assert fields.api_key == "gpustack_83f8bd657a4549fb_a081b4e1ca61871ea7dfa96d84143c34"
    assert result.channel_line == (
        "bxz-uat-deepseek-v4.1-flash-test-fyh bxz-uat-deepseek-v4.1-flash-test OpenAI "
        "bxz-uat-deepseek-v4.1-flash-test-fyh "
        "bxz-uat-deepseek-v4.1-flash-test-fyh->deepseek-v4.1-flash-1017-prod "
        "https://pharmaron.r2ai.com.cn/v1 "
        "gpustack_83f8bd657a4549fb_a081b4e1ca61871ea7dfa96d84143c34"
    )


if __name__ == "__main__":
    test_path_model_openai_block()
    test_path_model_without_leading_slash()
    print("ok")
