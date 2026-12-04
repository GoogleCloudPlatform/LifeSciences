# Scion Web UI Setup Walkthrough for OASE

This visual guide walks through configuring an OASE project manually in the **Scion Hub Web UI**.

> **Prerequisites:** Complete [Step 1 (Deploy a Scion Hub)](../README.md#step-1-deploy-a-scion-hub) and [Step 2 (Create a GCP Service Account for OASE Agents)](../README.md#step-2-create-a-gcp-service-account-for-oase-agents) in the [OASE README](../README.md) first. If you plan to use an external agent harness (Antigravity, Gemini Agent, Science Workbench, or another MCP client), [`surface-bridge`](../surface-bridge/README.md) can automate steps 1–6 via `create_project` (`oase-bridge create-project`) or steps 1–7 via `bootstrap_campaign` with `create_project=true` (`oase-bridge bootstrap-campaign --create-project`).

For general Scion Hub project administration, see the official [Scion Hosted User Guide](https://googlecloudplatform.github.io/scion/hosted/user/hosted-user/).

---

## 1. Create a New Project in Scion

From the Scion **Dashboard**, locate **Quick Actions** and click **Create Project** (*Add a project workspace*):

![Scion Dashboard - Create Project](images/01-dashboard-create-project.png)

In the **Create Project** dialog:
1. Set **Name** to `open-agentic-science-engine` (or a dedicated project slug for your campaign).
2. Set **Workspace Type** to **Hub-managed Workspace** (*A workspace managed by the Hub. No git repository required.*).
3. Verify **Slug** matches your chosen project name.
4. Click **Create Project**.

![Create Project Form](images/02-create-project-form.png)

---

## 2. Open Project Settings

Once the project workspace is created, click **Settings** in the top-right corner of the project overview page:

![Project Overview - Settings](images/03-project-overview-settings.png)

---

## 3. Register the GCP Service Account

In **Settings**, scroll to **Resources** (*Project-scoped resources available to agents*) and select the **GCP Service Accounts** tab:

1. Click **+ Register Existing**:

![Project Resources - Register Existing GCP Service Account](images/04-project-resources-service-account.png)

2. In the **Register GCP Service Account** dialog, enter your **Service Account Email** (`oase-agent-sa@<PROJECT_ID>.iam.gserviceaccount.com`). The **GCP Project ID** is auto-detected from the email. Click **Register**:

![Register GCP Service Account Dialog](images/05-register-service-account-dialog.png)

---

## 4. Assign the Default Service Account in Auth & Security

Scroll back up to **Configuration** and select the **Auth & Security** tab:

1. Set **Default Service Account** to **Assign Service Account**.
2. Under **Service Account**, select `oase-agent-sa@<PROJECT_ID>.iam.gserviceaccount.com`.
3. Click **Save Configuration**.

![Configuration - Auth & Security Assign Service Account](images/06-auth-security-assign-service-account.png)

---

## 5. Add the `tools` Shared Directory

In the **Resources** section, select the **Shared Directories** tab and click **+ Add Directory**:

![Resources - Shared Directories](images/07-resources-shared-directories.png)

In the **Add Shared Directory** dialog, set **Name** to `tools`, leave **Read-only** and **Mount in workspace** unchecked (so it mounts read-write at `/scion-volumes/tools`), and click **Create**:

![Add Shared Directory - tools](images/08-shared-directory-tools.png)

---

## 6. Import OASE Agent Templates

In the **Resources** section, select the **Templates** tab:

1. Select **Import from URL**.
2. Enter the GitHub URL for the OASE templates:
   ```text
   https://github.com/GoogleCloudPlatform/LifeSciences/tree/main/applications/open-agentic-science-engine/templates
   ```
3. Click **Import Templates**:

![Resources - Import Templates from URL](images/09-resources-templates-import-url.png)

4. In the **Select Templates to Import** dialog, check **Select All** and click **Import Selected**:

![Select Templates to Import](images/10-select-templates-to-import.png)

---

## 7. Create and Start the `controller` Agent

1. In the left navigation sidebar under **MANAGEMENT**, select **Agents**:

![Sidebar - Select Agents](images/11-sidebar-select-agents.png)

2. Click **+ Create Agent**:

![Agents - Create Agent](images/12-agents-create-agent.png)

3. In the **Create Agent** form:
   - Set **Agent Name** to `controller`.
   - Confirm **Project** is your OASE project.
   - Set **Template** to `research-operations-controller (project)`.
   - Uncheck **Notify me on important agent state changes**.
   - Click **Start**:

![Create Agent - controller](images/13-create-agent-controller.png)

---

## 8. Open Chat and Set `controller` as the Thread Default Agent

1. Once `controller` is running, click **Chat** in the top navigation bar:

![Agent Running - Select Chat](images/14-agent-running-select-chat.png)

2. In the **Projects** panel on the left, expand your OASE project, click the three-dot menu (`⋮`), select **+ NEW THREAD**, and name the thread `operations`:

![Scion Chat - New Thread](images/15-chat-new-thread.png)

3. At the bottom-left of the chat panel (above the message input box), click **`no agent`** and select **`controller`** as the thread default agent:

![Scion Chat - Set Thread Default Agent to controller](images/16-chat-thread-default-agent.png)

---

## Next Steps

Message `controller` in the `operations` thread with your program directive. The controller automatically runs `bootstrapper` to provision the `oase` CLI environment and launches `science-program-lead` and `head-of-discovery` — see [Running an OASE Program](quickstart-pilot.md).
