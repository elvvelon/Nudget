# Nudget — AI-Powered Kanban & Anti-Procrastination Hub

> **Frontend repository:** [elvvelon/NudgetFront](https://github.com/elvvelon/NudgetFront)

## Overview

**The Problem:**
Student teams and indie developers often struggle with two major bottlenecks when starting a new project: **initial task paralysis** (spending hours manually breaking down raw assignment requirements or specs into actionable tickets) and **silent procrastination** (tasks sitting idle in "In Progress" for days while deadlines quietly approach). Traditional tools act as passive storage for cards—they don't help you decompose unstructured requirements, nor do they actively hold team members accountable in a fun, engaging way.

**Who It’s For:**

Student project groups, hackathon squads, and small development teams looking for a lightweight, developer-friendly Kanban workspace that actively assists in planning and keeps momentum going through smart Discord integrations.

---

## Our Team

* [Danylo Maister](https://github.com/elvvelon)
* [Anastasiia Yermak](https://github.com/nastyaermak)

---

## Core Functionality

* **JWT Authentication & User Profiles:** Secure sign-up, login, token refresh, and personal profile management.

* **Workspace & Board Management:** Create and customize project boards with configurable columns (e.g., `Backlog`, `To Do`, `In Progress`, `Code Review`, `Done`).

* **Rich Task Cards:** Create, edit, and reorder cards featuring descriptions, priority levels (`Low`, `Medium`, `High`, `Critical`), due dates, and team member assignments.

* **Actionable Subtasks (Checklists):** Break individual cards down into trackable checklist items to monitor granular progress.

* **Activity & Stagnation Tracking:** Automatic tracking of card state transitions and `updated_at` timestamps to detect idle or blocked tasks.

---

## User Roles & Permissions

Roles are assigned **per board** (`BoardMember`), allowing a user to be a Team Lead on one project and a Guest on another:

| Role | Capabilities & Permissions |
| :--- | :--- |
| **Owner (Team Lead)** | • Full control over board settings, columns, and deletion.<br>• Invite/remove board members and assign roles.<br>• Configure the Discord Webhook URL and auto-nudge settings.<br>• All Member capabilities (cards, subtasks, manual nudges, AI assistant & task breakdown). |
| **Member (Contributor)** | • Create, edit, assign, and move task cards.<br>• Manage and check off subtasks.<br>• Trigger manual "Nudge" reminders for stagnant tasks.<br>• Chat with the board AI assistant and generate/apply AI task breakdowns. |
| **Viewer (Guest)** | • Read-only access to the board, columns, cards, and progress checklists.<br>• Cannot modify board state, create tasks, trigger notifications, or use AI endpoints. |

---

## Beyond CRUD: Key Differentiators

To satisfy advanced project requirements, Nudget implements two core non-trivial features:

### 1. **AI Assistant & Goal-to-Tasks Breakdown (Groq LLM):**
* Powered by **Groq** (`openai/gpt-oss-120b` by default via the OpenAI-compatible Chat Completions API); every AI request automatically includes a live JSON snapshot of the board (columns, cards, subtasks, members) from the database.
* **Board Chat (`POST /api/boards/{id}/ai-chat/`):** Members can chat with the assistant (with optional conversation `history`) to prioritize tasks, spot bottlenecks, or ask questions about the board.
* **Human-in-the-Loop Breakdown (`POST /api/boards/{id}/ai-breakdown/` → `POST /api/boards/{id}/ai-breakdown/apply/`):** Send a high-level goal to get a validated JSON draft of suggested cards and subtasks (avoiding duplicates of existing cards). After review on the frontend, `/apply/` saves the approved tasks, subtasks, and activities atomically.

### 2. **Uniform Discord Notifications & Procrastination Nudging:**
* Each board can be linked to a Discord channel via a standard webhook URL, with per-board controls (`auto_nudge_enabled`, `nudge_cooldown_hours`, `max_auto_nudges`) and per-column stagnation thresholds (defaults: **5 days** for `To Do`, **3 days** for active columns, skipped for `Done`).
* **Assignment Alerts:** When members are assigned to a card, the board's Discord channel receives a notification tagging the newly assigned users (`<@discord_id>`).
* **Manual Nudge:** Team members (`Member` / `Owner`) can trigger `POST /api/cards/{id}/nudge/` on any unfinished assigned card to ping all its assignees in Discord, protected by an anti-spam cooldown.
* **Automated Stagnation Digest:** Running `python manage.py send_auto_nudges` (e.g., via `cron`, with `--dry-run` support) groups stagnant cards per user into a single board digest and stops after 3 reminders per card until the card or its subtasks are updated.

---

## Getting Started

### Prerequisites
* Python 3.10+
* (Optional) Frontend client: [NudgetFront](https://github.com/elvvelon/NudgetFront)

### 1. Clone and set up a virtual environment

```bash
git clone https://github.com/elvvelon/Nudget.git
cd Nudget
python3 -m venv .venv
```

Activate the virtual environment:
* **macOS / Linux:** `source .venv/bin/activate`
* **Windows (PowerShell):** `.venv\Scripts\Activate.ps1`

### 2. Configure environment variables (Groq AI)

Copy `.env.example` to `.env` and set your API key from [Groq Console](https://console.groq.com/keys):

```bash
cp .env.example .env
```

```env
GROQ_API_KEY=gsk_your_api_key_here
GROQ_MODEL=openai/gpt-oss-120b
```

### 3. Install dependencies and apply migrations

```bash
pip install -r requirements.txt
python manage.py migrate
```

### 4. Run the development server

```bash
python manage.py runserver
```

The API will be available at `http://127.0.0.1:8000/api/` (Django Admin at `http://127.0.0.1:8000/admin/`).  
CORS is pre-configured for the [NudgetFront](https://github.com/elvvelon/NudgetFront) dev server (`http://localhost:5173` / `http://localhost:4173`).

You can also import [docs/nudget.postman_collection.json](docs/nudget.postman_collection.json) into Postman to test all endpoints.

### 5. Run tests

```bash
python manage.py test
```

### 6. Automated Discord Nudges (Cron)

Preview stagnant cards without sending webhooks:

```bash
python manage.py send_auto_nudges --dry-run
```

Schedule periodic checks with `crontab -e` (e.g., every hour — per-board cooldowns prevent duplicate spam):

```cron
0 * * * * cd /path/to/Nudget && .venv/bin/python manage.py send_auto_nudges
```
