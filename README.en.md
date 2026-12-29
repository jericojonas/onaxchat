# OnaxChat

**An open-source live chat platform you can self-host.**

[Bahasa Indonesia](README.md) · [GitHub](https://github.com/jericojonas/onaxchat) · [Bug reports](https://github.com/jericojonas/onaxchat/issues)

[![CI](https://github.com/jericojonas/onaxchat/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jericojonas/onaxchat/actions/workflows/ci.yml)

OnaxChat helps teams support customers through a website widget and an agent inbox. It focuses on a clean, straightforward experience, with AI options that operators can configure themselves.

## Why OnaxChat

OnaxChat grew out of experience with paid live chat services: costs can be high, including pricing models that charge for every agent. AI integrations can add more expense through both service fees and API usage. Meanwhile, some free alternatives lack features needed for everyday support work.

The goal is to offer a self-hostable, open-source alternative with practical support workflows and optional AI integrations—without OnaxChat per-agent license fees. Onax means **On Axis**; the **O** also stands for *open source*.

Self-hosting does not mean zero cost: servers, domains, backups, and third-party API usage may still cost money. OnaxChat does not include API credits.

## Development principles

OnaxChat prioritizes:

- **Speed and practicality** for customer support workflows.
- **Simplicity and ease of use**, including for new users.
- A **clean interface** that emphasizes useful information and actions.
- **Optional, configurable AI**, with operators and agents remaining in control.

## Features

### Customer widget

- Per-site/group widgets with greetings, welcome messages, logos, and routing settings.
- Customizable pre-chat forms, including group selection and custom fields.
- Customer conversation history and image, PDF, and video attachments.
- Direct chat pages that can be shared or linked from a website.

### Agent inbox

- Real-time inbox with search and filters.
- Conversation assignment, transfer, takeover, supervision, and archiving.
- Tags, internal notes, and canned responses.
- Team and group management, roles (`admin`, `agent`, `bot`), capacity, and chat acceptance status.

### Reporting

- Summaries of incoming and missed chats, queues, response times, and duration.
- Agent activity and performance, with summaries by tag and form.
- CSV report export.

### Optional AI integrations

- Supported providers include Gemini, OpenAI, and Qwen.
- A Knowledge Base to provide context for AI responses.
- Admin-configured AI tools and handoff to human agents.
- AI credentials and settings are managed through the server-side AI Vault.

AI must be configured by the operator; OnaxChat does not provide it as a paid service. AI responses can be wrong, so agents should review conversations. When an external AI provider is enabled, data sent to it is subject to your configuration and that provider's policies.

## Getting started

### Requirements

- Python 3.11 or later.
- SQLite (the default database). PostgreSQL HA requires a separate operator-provided configuration and only accepts private RFC 1918 IPv4 hosts.

### Local installation

```bash
git clone https://github.com/jericojonas/onaxchat.git
cd onaxchat
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Create the first admin account. The command interactively asks for an account name and password; passwords must be at least 12 characters.

```bash
python manage.py create-agent --role admin
```

Run the local server:

```bash
uvicorn app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/agent` and sign in with the admin account you created. The local SQLite database is created under `data/`.

### Forgot password

Another admin can reset the password from the **Tim** (Team) menu. If there is no other admin, run this on the server:

```bash
python manage.py reset-password --name ACCOUNT_NAME
```

For Docker installations, see [Lupa password in DOCKER.md](DOCKER.md#lupa-password) (Indonesian).

### Add a widget to your website

After creating a widget in the agent settings, OnaxChat provides a preview URL and an embed snippet. Example snippet format:

```html
<script defer src="https://CHAT_HOST/static/embed.js" data-widget="WIDGET_ID"></script>
```

Replace the host and ID with values from your installation, then configure allowed website origins in the widget settings. **Note:** the available embed loader currently does not activate in touch/mobile browsers. For mobile visitors, use the direct chat page `/chat/WIDGET_ID` or integrate that page another way.

## Technology

- **Backend:** Python, FastAPI
- **Interface:** HTML, CSS, JavaScript
- **Database:** SQLite by default; PostgreSQL HA is supported with separate configuration and private RFC 1918 IPv4 hosts

Tests run by CI:

```bash
python -m unittest discover -s tests
node --test tests/*.cjs
```

CI uses Python 3.11 and Node.js 20.

## Security, costs, and limitations

- OnaxChat is software you host and operate yourself, not a managed hosting service.
- OnaxChat charges no per-agent license fee and includes no API usage credits. Server, domain, backup, and AI provider costs are the operator's responsibility.
- Customer satisfaction surveys/ratings are not available yet.
- The provided embed loader does not yet support touch/mobile browsers; see the integration notes above.
- A single-server [Docker Compose package with Cloudflare Tunnel](DOCKER.md) (Indonesian) is included. Scheduled backups, monitoring, and server hardening remain the operator's responsibility.
- Do not publish credentials or customer data. Use HTTPS for network-accessible deployments and review your provider's privacy policy before enabling external AI.

## Contributing

Bug reports, suggestions, and pull requests are welcome through [GitHub Issues](https://github.com/jericojonas/onaxchat/issues) and [Pull Requests](https://github.com/jericojonas/onaxchat/pulls). Read the [Contributing Guide](CONTRIBUTING.md) and [Code of Conduct](CODE_OF_CONDUCT.md). For security concerns, follow the [Security Policy](SECURITY.md); do not post details of an unfixed vulnerability in a public issue.

## License

OnaxChat is licensed under the [GNU AGPL-3.0-only](LICENSE). AGPLv3 has specific terms for modified versions that enable remote network interaction, including an obligation to offer the Corresponding Source to users interacting with them. Read the full [LICENSE](LICENSE); this summary is not legal advice. See [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES) for dependency attributions.
