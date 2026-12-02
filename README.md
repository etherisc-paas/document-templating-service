# 🚀 Document Template Processing Service

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-1.1.0-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?style=for-the-badge&logo=docker&logoColor=white)](https://hub.docker.com)
[![License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](./LICENSE)
[![Documentation](https://img.shields.io/badge/Documentation-Available-green?style=for-the-badge)](./docs/)

A lightweight microservice for processing Word document templates with data injection and PDF conversion. Combines the power of [docxtpl](https://docxtpl.readthedocs.io/) templating with [Gotenberg](https://gotenberg.dev) PDF generation.

**🔍 NEW: Integrated Template Linting** - All templates are automatically validated before processing with comprehensive error reporting.

## ✨ Features

- 📄 Process `.docx` templates with dynamic data
- 🔄 Convert results to PDF automatically  
- 🚀 Fast REST API built with FastAPI
- 🔍 **NEW**: Integrated Template Linting with strict validation by default
- 🐳 Docker-ready with compose setup
- ☸️ Kubernetes deployment manifests
- 📚 Comprehensive documentation and examples

## 🚀 Quick Start

```bash
# Clone and start with Docker Compose
git clone <repository-url>
cd document-templating-service
docker compose up -d

# Service will be available at http://localhost:8000
```

## 📖 Documentation

- **[📋 Installation Guide](docs/installation.html)** - Complete setup instructions  
- **[🔧 Usage Guide](docs/usage.html)** - Service usage and templating examples
- **[🖼️ Image Support Guide](docs/image-support.html)** - Include inline images in templates
- **[🔍 DocX Linter Guide](docs/docx-linter.html)** - **NEW**: Validate Jinja templates in Word documents
- **[🐳 Docker Integration Guide](docs/integration.html)** - Integrate with existing Docker Compose stacks

## 🛠️ Technology Stack

- **Backend:** FastAPI 0.115.6, Python 3.12
- **Templating:** docxtpl 0.19.0 (Jinja2-based)
- **PDF Generation:** Gotenberg 8
- **Deployment:** Docker, Kubernetes

## 📊 Updated Dependencies (v1.1.0)

This version includes major dependency updates:
- Python 3.8 → 3.12
- FastAPI 0.68.0 → 0.115.6  
- Pydantic 1.8.2 → 2.10.3
- All dependencies updated to latest stable versions

## 🤝 Contributing

Feel free to open issues and pull requests. Please include a description with your PR.

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 👨‍💻 Author

**Etherisc GmbH** (Originally created by [M.B.C.M (PapiHack)](https://github.com/PapiHack))  
[![Twitter](https://img.shields.io/twitter/follow/the_it_dev?style=social)](https://twitter.com/the_it_dev)

---

> 💡 **Need help?** Check the [documentation](docs/) or open an issue!

## Template policy (what a template may contain)

Templates are untrusted input. Before anything is rendered, every piece of template source that docxtpl hands to Jinja (document, headers,
footers) is checked against a **whitelist over the Jinja syntax tree** (`template_policy.py`). Allowed: variables, attribute and item access
(`{{ customer.address.city }}`, `{{ items[0] }}`), `for` loops (including `{%tr for ... %}` / `{%p for ... %}`), `if`/`elif`/`else`,
comparisons, `and`/`or`/`not`, `+ - / // %`, `~`, inline `if`, a short list of harmless filters (`default`, `length`, `upper`, `lower`,
`title`, `round`, ...) and tests (`defined`, `none`, `odd`, ...). Everything else is refused with HTTP 400 and
`error_type: template_policy_violation` plus a short list of the violations (never the whole payload): calls of any kind, macros, imports,
includes, `extends`, `set`, `with`, filter blocks, names or attributes that start with an underscore, the Jinja globals
(`cycler`, `joiner`, `namespace`, `lipsum`, `range`, `dict`, `self`), `*` and `**`, dict literals, other filters, and templates that are
too large or nested too deeply. The Jinja environment has no globals at all.

`TEMPLATE_POLICY=enforce` (default) | `audit` (log only, for a roll-out) | `off`; `TEMPLATE_ALLOWED_FILTERS` and `TEMPLATE_ALLOWED_TESTS`
are comma-separated lists; `TEMPLATE_MAX_NODES` (20000), `TEMPLATE_MAX_DEPTH` (30), `TEMPLATE_MAX_LOOP_DEPTH` (4).
Why: in November 2026 an attacker uploaded Word templates with Jinja code that reached `os.popen` through `cycler.__init__.__globals__`.
The sandbox stops that; the policy makes sure such a template is not even accepted. The real templates of the callers (Desk invoices
and offers, Verde policy documents) use only variables and table loops.
