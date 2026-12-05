# Rustin AI. 🤖
Assistant by Design. Developer by Nature.

Welcome to the **Rustin AI** repository! This is a powerful, locally-hosted AI agent built on top of [Chainlit](https://chainlit.io), [LangGraph](https://langchain-ai.github.io/langgraph/), and [Ollama](https://ollama.com/). It is designed to act as your personal chatting assistant and coding agent capable of writing code, managing files, and executing terminal commands autonomously.

## ✨ Features

- **Conversational UI**: Clean, interactive, and responsive web interface powered by Chainlit.
- **Local AI Execution**: Native integration with Ollama for running open-source LLMs locally, ensuring complete privacy and fast inference.
- **Graph-Based Reasoning**: Implements LangGraph for complex reasoning loops, tool-use coordination, and state management.
- **Restricted Execution Environment**: Executes terminal commands through an in-process Python runner (`sandbox/shell.py`) with `shell=False` for allowlisted interpreters/package managers, shell-operator rejection, path-checked arguments, interactive user approval for non-allowlisted commands, and dedicated project-jailed file/system tools (`sandbox/fs_ops.py`) with recoverable `.model/trash/` deletion. Also includes an optional **Docker Sandbox** toggle (auto-shown when Docker is installed) that runs commands and scripts inside a hardened container (`--cap-drop=ALL`, `no-new-privileges`, memory/CPU/PID limits, `/workspace`-only bind mount).
- **Vision Support**: Fully capable of processing image uploads and converting them for Vision-Language Models (VLMs).
- **Project Isolation**: Maintains separate workspace states and local SQLite chat histories across different threads and development projects.
- **Native Git Management**: Capable of reading `.gitignore` files, managing git repositories, and generating structured artifacts.

## 📸 Screenshots
*Agent Welcome Screen and Project Setup*
![Welcome Screen](docs/screenshots/Landing_page.png)
*Create New Projects!*
![Create New Projects](docs/screenshots/Create-new-project.gif)
*Agent Uses Tool Calling for executing tasks*
![Working Agent](docs/screenshots/working_agent.png)

## 🗂️ Project Structure

```
Rustin-AI/
│
├── app.py                   # Chainlit entry point (UI, auth, message routing)
├── main.py                  # pywebview desktop launcher
│
├── agent/                   # LangGraph workflow
│   ├── graph.py             # Graph compilation & edges
│   ├── nodes.py             # Orchestrator LLM node functions
│   └── states.py            # AgentState TypedDict
│
├── core/                    # AI models, prompts, and memory
│   ├── models.py            # LLM instances (Gemini, Ollama)
│   ├── prompts.py           # System prompt templates
│   └── memory.py            # ChromaDB long-term memory (RAG)
│
├── tools/                   # LangChain @tool definitions
│   └── coding_tools.py      # Terminal, file, and Git tools
│
├── sandbox/                 # Execution environments
│   ├── shell.py             # Restricted command runner & path jailing
│   ├── fs_ops.py            # Dedicated jailed file & script tools
│   └── docker_sandbox.py    # Optional hardened Docker container runner
│
├── services/                # Third-party service wrappers
│   ├── git_manager.py       # Git operations via dulwich
│   └── ollama_manager.py    # Ollama server lifecycle
│
├── db/                      # Database layer
│   ├── database.py          # SQLite schema init & patching
│   └── migrate.py           # One-off data migrations
│
├── api/                     # FastAPI route handlers
│   └── projects.py          # Project CRUD endpoints
│
├── scripts/                 # Developer utility scripts
│   ├── query_db.py          # Inspect recent threads
│   ├── test_db.py           # List projects in DB
│   └── test_users.py        # List users in DB
│
├── tests/                   # Unit & integration tests
│   ├── test_sandbox.py      # Sandbox path jailing & shell tests
│   ├── test_safe_ops.py     # Restricted terminal & fs_ops tests
│   └── test_tools.py        # Tool function tests
│
├── public/                  # Static assets
│   ├── custom.css           # Chainlit UI overrides
│   └── custom.js            # Chainlit UI extensions
│
├── docs/                    # Documentation assets
│   └── screenshots/         # UI screenshots
│
└── local_rag_db/            # ChromaDB persistent vector store
```

## 🚀 Getting Started

### Prerequisites

To run this project, you will need the following installed on your system:
- **Python 3.10+**
- **Node.js** (Optional — only if your projects use Node)
- **Docker** (Optional — enables strict container-isolated execution via Settings)
- **Git**
- **[Ollama](https://ollama.com/)** (Required for local LLM execution)

### Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/niranjan-op/Rustin-AI
   cd Rustin-AI
   ```

2. **Create a virtual environment:**
   ```bash
   # On Windows
   python -m venv .venv
   .venv\Scripts\activate

   # On Mac/Linux
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. **Install the Python dependencies:**
   Ensure your virtual environment is active, then install the required libraries:
   ```bash
   pip install -r requirements.txt
   ```
4. **Create a .env file**:
   Create a .env file in the same directory, run the following command and paste it into the .env
   ```bash
   chainlit create-secret
   ```
  Add your google genai api key into the env file as 
  ```bash
  GOOGLE_API_KEY = ""
  ```

  **NOTE:**
  The project supports use of ollama models. To use them, modify the base_llm in `core/models.py` as:
  ```python
  base_llm = ChatOllama(
    model="model_name", temperature=0.5, base_url="http://127.0.0.1:11434"
    )
  ```
  
### Usage

To start the agent's GUI interface, run the Chainlit server from the root directory:

```bash
py main.py
```

This will open a GUI interface to the Rustin AI Agent.

From the interface, you can start a new chat, ask the agent to write code, upload images for vision tasks, and give the agent access to run safe terminal commands by toggling the "Terminal Access" setting!

## 🛡️ Security

Rustin AI layers dedicated file/system tools (`sandbox/fs_ops.py`) with a restricted command runner (`sandbox/shell.py`):
- **Path Jailing & Recoverable Delete**: All file tools and path-like command arguments are validated with `resolve_in_project` to prevent traversal or symlink escapes outside the project root, and `delete_path` moves files into `.model/trash/` instead of deleting permanently.
- **Restricted Terminal**: Allowlisted programs (`python`, `python3`, `py`, `pip`, `pip3`, `node`, `npm`, `npx`) execute directly with `shell=False` and no shell operators (`&&`, `|`, `;`, `>`, `<`). Non-allowlisted commands require explicit user approval in Chainlit (120s timeout), alongside a 36-pattern blocklist.
- **Optional Docker Sandbox (Strict Mode)**: When Docker is installed, enabling **Use Docker Sandbox (Strict Isolation)** in Settings runs terminal commands and `run_script`/`install_packages` inside a dedicated container mounting only the active project at `/workspace`, with `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, and configurable limits (`RUSTIN_DOCKER_IMAGE`, `RUSTIN_DOCKER_NETWORK`, `RUSTIN_DOCKER_MEMORY`, `RUSTIN_DOCKER_CPUS`, `RUSTIN_DOCKER_PIDS_LIMIT`; set `RUSTIN_DOCKER_NETWORK=none` for air-gapped runs).
- **Local Mode Limitation**: In non-Docker local mode, allowed interpreters (`python`/`node`) can still execute arbitrary code at the OS level; enable Docker Sandbox mode when strict OS-level containment is needed.
