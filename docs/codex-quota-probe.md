# Codex 配额探测协议

本文档整理 `sub2api` 当前用于探测 OpenAI OAuth 账号 Codex 配额的协议细节，并对应说明仓库内的探测脚本用法。

## 适用范围

该协议适用于：

- `platform = openai`
- `type = oauth`
- 通过 ChatGPT 内部 Codex 接口探测 5 小时和 7 天窗口配额

该协议不适用于：

- OpenAI API Key 账号
- 本地 `quota_limit` / `quota_used` 这类平台侧额度
- Gemini 本地配额模拟

## 总体思路

探测不是调用独立的 billing/quota 接口，而是向 ChatGPT 的 Codex Responses 接口发送一个最小请求，再从响应头读取额度信息。

核心流程：

1. 发送一个最小 `responses` 请求到 `https://chatgpt.com/backend-api/codex/responses`
2. 使用 OAuth `access_token` 作为 `Authorization: Bearer ...`
3. 带上 `chatgpt-account-id`
4. 从响应头读取 `x-codex-primary-*` 与 `x-codex-secondary-*`
5. 根据 `window_minutes` 将 `primary/secondary` 归一化为 `5h/7d`

这也是仓库后端 `AccountUsageService.probeOpenAICodexSnapshot(...)` 使用的思路。

## 请求信息

### URL

```text
POST https://chatgpt.com/backend-api/codex/responses
```

### 必要请求头

```http
Authorization: Bearer <access_token>
Content-Type: application/json
Accept: text/event-stream
OpenAI-Beta: responses=experimental
Originator: codex_cli_rs
Version: 0.104.0
User-Agent: codex_cli_rs/0.104.0
chatgpt-account-id: <chatgpt_account_id>
```

说明：

- `Authorization` 使用 OpenAI OAuth `access_token`
- `chatgpt-account-id` 来自 OAuth token claim 或账号凭证
- `Accept: text/event-stream` 与 Codex 客户端保持一致
- `Originator`、`Version`、`User-Agent` 复用 Codex CLI 风格

### 最小请求体

```json
{
  "model": "gpt-5.1-codex",
  "input": [
    {
      "role": "user",
      "content": [
        {
          "type": "input_text",
          "text": "hi"
        }
      ]
    }
  ],
  "stream": true,
  "store": false,
  "instructions": "You are a helpful assistant."
}
```

说明：

- `store: false` 对 OAuth 账号很重要
- `stream: true` 与仓库当前 probe 实现保持一致
- `instructions` 为 Responses API 必填字段
- `model` 默认使用 `gpt-5.1-codex`

## 响应头

探测主要读取以下响应头：

```text
x-codex-primary-used-percent
x-codex-primary-reset-after-seconds
x-codex-primary-window-minutes
x-codex-secondary-used-percent
x-codex-secondary-reset-after-seconds
x-codex-secondary-window-minutes
x-codex-primary-over-secondary-limit-percent
```

字段含义：

- `used-percent`: 当前窗口已使用百分比
- `reset-after-seconds`: 距离重置还剩多少秒
- `window-minutes`: 当前窗口长度，单位分钟
- `primary-over-secondary-limit-percent`: 主窗口相对次窗口的附加限制百分比

## 归一化规则

`primary` 和 `secondary` 这两个名字本身并不稳定，真正要看 `window_minutes`。

归一化规则如下：

1. 如果两个窗口长度都存在：
   - 更小的窗口映射为 `5h`
   - 更大的窗口映射为 `7d`
2. 如果只知道一个窗口长度：
   - `<= 360` 分钟按 `5h` 处理
   - `> 360` 分钟按 `7d` 处理
3. 如果两个 `window_minutes` 都缺失：
   - 回退到旧假设：`primary = 7d`，`secondary = 5h`

归一化后建议使用以下字段：

```text
codex_5h_used_percent
codex_5h_reset_after_seconds
codex_5h_reset_at
codex_7d_used_percent
codex_7d_reset_after_seconds
codex_7d_reset_at
codex_usage_updated_at
```

## 状态码约定

- `HTTP 2xx` 且带配额头：正常解析
- `HTTP 429` 且带配额头：仍可视为一次有效快照
- 返回成功但没有 `x-codex-*` 头：无法得到额度信息
- 网络错误或鉴权失败：探测失败

`sub2api` 后端当前也是按这个思路处理，尤其是 `429 + 配额头` 会被接受为有效额度快照。

## cURL 示例

```bash
curl -X POST 'https://chatgpt.com/backend-api/codex/responses' \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -H 'OpenAI-Beta: responses=experimental' \
  -H 'Originator: codex_cli_rs' \
  -H 'Version: 0.104.0' \
  -H 'User-Agent: codex_cli_rs/0.104.0' \
  -H "Authorization: Bearer $OPENAI_ACCESS_TOKEN" \
  -H "chatgpt-account-id: $CHATGPT_ACCOUNT_ID" \
  --data-binary '{
    "model": "gpt-5.1-codex",
    "input": [
      {
        "role": "user",
        "content": [
          {
            "type": "input_text",
            "text": "hi"
          }
        ]
      }
    ],
    "stream": true,
    "store": false,
    "instructions": "You are a helpful assistant."
  }'
```

如需只看响应头，可追加：

```bash
-o /dev/null -D headers.txt
```

## Python 脚本

仓库已提供脚本：

```text
tools/probe_codex_quota.py
```

### 脚本功能

- 自动发起 Codex quota probe
- 自动从 access token 中解析：
  - `chatgpt_account_id`
  - `chatgpt_user_id`
  - `email`
  - `plan_type`
- 输出原始响应头
- 输出归一化后的 `5h/7d` 结果
- 接受 `429 + x-codex-*` 作为有效配额快照

### 使用方式

方式一：命令行直接传参

```bash
python3 tools/probe_codex_quota.py \
  --access-token "$OPENAI_ACCESS_TOKEN" \
  --chatgpt-account-id "$CHATGPT_ACCOUNT_ID"
```

方式二：使用环境变量

```bash
export OPENAI_ACCESS_TOKEN="..."
export CHATGPT_ACCOUNT_ID="..."
python3 tools/probe_codex_quota.py
```

### 输出示例

```json
{
  "http_status": 200,
  "response_headers": {
    "x-codex-primary-used-percent": "1",
    "x-codex-primary-reset-after-seconds": "6621",
    "x-codex-primary-window-minutes": "300",
    "x-codex-secondary-used-percent": "10",
    "x-codex-secondary-reset-after-seconds": "2798",
    "x-codex-secondary-window-minutes": "10080"
  },
  "snapshot_normalized": {
    "used_5h_percent": 1.0,
    "reset_5h_seconds": 6621,
    "window_5h_minutes": 300,
    "used_7d_percent": 10.0,
    "reset_7d_seconds": 2798,
    "window_7d_minutes": 10080
  }
}
```

## 注意事项

- 探测请求本身可能对窗口使用量产生轻微影响
- 不要高频探测，建议做最小必要查询
- 该协议依赖 ChatGPT 内部 Codex 接口，未来字段或行为可能变化
- `primary/secondary` 的含义不要硬编码，始终以 `window_minutes` 为准

## 代码对应位置

后端实现参考：

- `backend/internal/service/account_usage_service.go`
- `backend/internal/service/openai_gateway_service.go`

脚本参考：

- `tools/probe_codex_quota.py`
