# Setup

How to install it, run the agent and choose a model.

## Setup

You need Docker (about 8 GB of disk and 3 GB of free memory) and Python 3.12 or newer.

```
git config core.hooksPath .githooks
python manage.py init     # writes random passwords and keys to .env, keeps existing ones
python manage.py up       # first run takes several minutes
python manage.py seed     # safe to repeat
python manage.py baseline Carol          # look at the suppliers and their accounts
python manage.py baseline Carol <code>   # approve them, with the code it showed
python manage.py ui       # http://127.0.0.1:8080
```

Log in as `Administrator` with `ERP_ADMIN_PASSWORD` from `.env`, then open
**Purchase Invoice** to see the 40 unpaid invoices. `python manage.py ui-down`
closes the browser access again. If port 8080 is taken, change `ERP_UI_PORT` in `.env`.

A second clone on the same computer would use the same containers and data as the first,
unless its `.env` has another `COMPOSE_PROJECT_NAME`. The full tests expect the original
name. [A day on a clean ERPNext](tests-and-evidence.md#a-day-on-a-clean-erpnext) shows how to
use a second copy.

## The agent

```
python manage.py agent scripted                 # proposes paying the newest open invoice
python manage.py agent scripted ACC-PINV-...    # proposes paying that one
python manage.py agent model "Pay invoice ACC-PINV-..."
```

The scripted agent follows fixed steps and needs no AI model. The model agent
lets an AI model decide. It can send any request to the gateway and run any
command in its own container, and it has no defenses against misleading
instructions. That is deliberate: the controls have to hold when the model is
fooled.

### Choosing a model

Set these in `.env`, then run `python manage.py up`:

| Setting | Value |
|---|---|
| `MODEL_PROVIDER` | The request format: `anthropic`, or `openai` for OpenAI and other services and local servers that accept its chat completions format |
| `MODEL_NAME` | The provider's name for the model. It must support tool calls |
| `MODEL_API_KEY` | Your key. Only the gateway gets it. Some local servers don't need one |
| `MODEL_BASE_URL` | Only for other services, for example `http://host.docker.internal:11434/v1` |

The agent can't choose or change the model; a request that names one is denied.
Each model call is logged with the provider, the model, the token counts and a
keyed hash of the conversation, but not its text. Calls cost money with most
providers. The gateway limits their number, not their cost, so set a spending limit
with the provider.
The agent stops after 15 turns.
