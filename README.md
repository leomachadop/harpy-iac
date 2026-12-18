# HarpyBot

Proxy serverless na AWS para o bot do Telegram **HarpyBot**: intercepta as mensagens
pelo webhook, valida os usuários permitidos de forma **dinâmica** (SSM Parameter Store),
liga o PC de casa sob demanda via **Tuya Cloud API (Smart Life)** caso ele esteja desligado
e enfileira a mensagem no **Amazon SQS** para o agente local (Windows) consumir.

- **Custo:** US$ 0,00 — todos os recursos cabem no **AWS Always Free**.
- **IaC:** Terraform, estruturado em [`infra/`](infra/).
- **Runtime:** AWS Lambda **Python 3.13**, usando apenas biblioteca padrão + `boto3` (nativo).
- **Endpoint:** Lambda Function URL (`authorization_type = "NONE"`), sem API Gateway.

## Arquitetura

```
Telegram
   │  POST + header X-Telegram-Bot-Api-Secret-Token
   ▼
Lambda Function URL (authorization_type = NONE — sem API Gateway)
   │
   ▼
Lambda harpy-bot-webhook (python3.13, 128 MB, fora de VPC)
   ├─ SSM  /harpy-bot/telegram-webhook-secret  (SecureString) → valida origem (403 se inválido)
   ├─ SSM  /harpy-bot/allowed-users            (String, JSON) → allowlist por from.id, cache de 60s
   ├─ Tuya Cloud API (Western America, HMAC-SHA256)
   │    └─ switch_1 == false → liga o PC + avisa no Telegram (~30s)
   └─ SQS  harpy-bot-queue (Standard) — payload versionado v=1
                                        │
                                        ▼
                      Agente local (Windows) — consumidor SQS
```

## Estrutura do repositório

```
README.md                         # este guia
AGENTS.md                         # documentação detalhada (arquitetura, convenções e operação)
pytest.ini                        # configuração do pytest
requirements-dev.txt              # dependências apenas de teste (pytest, boto3)
infra/
  main.tf                         # terraform + provider AWS + default_tags
  variables.tf                    # variáveis de entrada (com validações)
  sqs.tf                          # fila harpy-bot-queue
  ssm.tf                          # parâmetros SSM (allowlist + webhook secret)
  iam.tf                          # role e policy de permissões mínimas da Lambda
  lambda.tf                       # Lambda, log group (7 dias), Function URL e permissions
  outputs.tf                      # Function URL, queue URL, nomes dos parâmetros etc.
  .terraform.lock.hcl             # lock dos providers (versionado)
src/webhook/
  handler.py                      # entrypoint handler.lambda_handler
  users_store.py                  # cache TTL de parâmetros SSM + allowlist dinâmica
  tuya_client.py                  # cliente Tuya (HMAC-SHA256, token, switch_1)
  tests/                          # testes unitários (pytest) com fakes, sem rede/AWS
.github/workflows/terraform.yml   # CI: fmt, validate, pytest e plan em PRs para main
```

## Regras de negócio (resumo)

1. **Origem:** o header `X-Telegram-Bot-Api-Secret-Token` é comparado com o segredo em
   `/harpy-bot/telegram-webhook-secret`. Inválido ou ausente → `403 Forbidden`.
2. **Allowlist dinâmica por `from.id`:** lida de `/harpy-bot/allowed-users` (JSON) com cache
   de 60s. `from.id` fora do JSON → ignorado com `200 OK`.
   - `group` / `supergroup` → perfil `casa`.
   - `private` → perfil igual ao valor do JSON (`admin`, `guest`, etc.).
3. **Filtro:** só processa updates com `message.text`. Foto, sticker, `callback_query`,
   `edited_message` etc. → `200 OK` sem efeitos colaterais.
4. **Tuya:** verifica `switch_1`; se `false`, liga o dispositivo e envia mensagem no
   Telegram avisando que o PC está ligando (~30s). Se `true`, não avisa.
5. **SQS:** sempre enfileira o payload versionado (mesmo se Tuya/Telegram falharem).
6. **Erros e privacidade:** qualquer exceção é capturada e logada apenas com tipo +
   status code (nunca texto de mensagem, tokens ou secrets). A Lambda sempre responde
   `200 OK` ao Telegram, exceto segredo inválido (`403`).

### Payload SQS (`v = 1`)

```json
{
  "v": 1,
  "profile": "casa",
  "chat_id": 123,
  "chat_type": "private",
  "from_id": 456,
  "message_id": 789,
  "text": "...",
  "raw_update": {}
}
```

## Allowlist dinâmica no SSM

Parâmetro `/harpy-bot/allowed-users` (`String`, tier `Standard`), no formato:

```json
{
  "12345678": "admin",
  "87654321": "guest"
}
```

Atualize sem `terraform apply` (a Lambda propaga em até 60s):

```bash
aws ssm put-parameter \
  --name /harpy-bot/allowed-users \
  --type String \
  --value '{"12345678":"admin","87654321":"guest"}' \
  --overwrite \
  --region sa-east-1
```

## Configuração do GitHub

| Tipo | Nome | Uso |
|---|---|---|
| Variable | `AWS_REGION` | Região AWS (padrão `sa-east-1`). |
| Variable | `TUYA_BASE_URL` | Endpoint Tuya Western America (`https://openapi.tuyaus.com`). |
| Secret | `AWS_ACCESS_KEY_ID` | Credencial AWS para o `terraform plan` no CI. |
| Secret | `AWS_SECRET_ACCESS_KEY` | Credencial AWS para o `terraform plan` no CI. |
| Secret | `TELEGRAM_BOT_TOKEN` | Token do bot (BotFather). |
| Secret | `TELEGRAM_WEBHOOK_SECRET` | `secret_token` do `setWebhook`, validado no header. |
| Secret | `TUYA_CLIENT_ID` | Access ID do projeto Tuya IoT. |
| Secret | `TUYA_CLIENT_SECRET` | Access Secret do projeto Tuya IoT. |
| Secret | `TUYA_DEVICE_ID` | ID do dispositivo Tuya que liga o PC (`switch_1`). |
| Secret | `ALLOWED_USERS_JSON` | Allowlist inicial: `{"<from.id>":"<perfil>"}`. |

```bash
gh variable set AWS_REGION --body "sa-east-1" --repo <owner>/<repo>
gh variable set TUYA_BASE_URL --body "https://openapi.tuyaus.com" --repo <owner>/<repo>
gh secret set TELEGRAM_BOT_TOKEN --repo <owner>/<repo>
gh secret set TELEGRAM_WEBHOOK_SECRET --repo <owner>/<repo>
```

> Nunca commite valores reais: `.env`, `*.tfvars` e `*.tfstate*` estão no `.gitignore`.

## Deploy

Pré-requisitos: Terraform ≥ 1.9, credenciais AWS com permissão para criar Lambda,
Function URL, SQS, SSM, IAM e CloudWatch Logs, projeto Tuya (Western America) e bot do
Telegram.

```bash
export TF_VAR_telegram_bot_token="<token>"
export TF_VAR_telegram_webhook_secret="<secret>"
export TF_VAR_tuya_client_id="<access-id>"
export TF_VAR_tuya_client_secret="<access-secret>"
export TF_VAR_tuya_device_id="<device-id>"
export TF_VAR_allowed_users_json='{"12345678":"admin"}'
# Opcionais (padrões): TF_VAR_aws_region=sa-east-1, TF_VAR_tuya_base_url=https://openapi.tuyaus.com

terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan
terraform -chdir=infra apply

terraform -chdir=infra output -raw lambda_function_url
```

Registre o webhook no Telegram com a Function URL e o mesmo `secret_token`:

```bash
FUNCTION_URL=$(terraform -chdir=infra output -raw lambda_function_url)

curl -sS -X POST "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\":\"${FUNCTION_URL}\",\"secret_token\":\"<TELEGRAM_WEBHOOK_SECRET>\",\"allowed_updates\":[\"message\"]}"

curl -sS "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo"
```

Inspecione a fila (atenção: `receive-message` consome a mensagem):

```bash
aws sqs receive-message \
  --queue-url "$(terraform -chdir=infra output -raw sqs_queue_url)" \
  --wait-time-seconds 10 --max-number-of-messages 1 --region sa-east-1
```

## Testes locais

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Windows
.venv/bin/python -m pip install -r requirements-dev.txt       # Linux/macOS
.venv/Scripts/python -m pytest                                # 89 testes, sem rede/AWS
```

## CI/CD

O workflow [`.github/workflows/terraform.yml`](.github/workflows/terraform.yml) roda em
PRs para `main`: `pytest` (Python 3.13), `terraform fmt -check -recursive`,
`terraform init`, `terraform validate` e `terraform plan`, usando as Variables/Secrets
acima.

## Próximos passos

- Implementar o **agente local (Windows)** que consome `harpy-bot-queue` com long polling
  e trata o payload `v=1`.
- Testar o fluxo real de mensagem no Telegram (incluindo o caminho de PC desligado →
  ligar + aviso).

Para detalhes de arquitetura, restrições de custo zero e convenções de desenvolvimento,
veja **[AGENTS.md](AGENTS.md)**.
