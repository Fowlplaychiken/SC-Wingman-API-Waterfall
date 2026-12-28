# Wingman API Waterfall

Choose a primary model and a backup for [Wingman AI](https://www.wingman-ai.com/). If your provider runs out of credits, Waterfall can send the request to the next model you chose. Use hosted services, a local model server or both.

**[Download the install ZIP](https://github.com/Fowlplaychiken/SC-Wingman-API-Waterfall/releases/latest)** · [Configuration and recovery](CONFIGURATION.md) · [Model comparisons](benchmarks/gemini-2026-11-22.md)

![How Wingman sends conversations and background requests to their own providers](docs/diagrams/WINGMAN-WATERFALL-FLOW.png)

## Set up your first backup

Requires Wingman AI 3.2.14 or later with the v3 skill interface. No other skill or game is required.

1. Back up your Wingman profile and any previous copy of the skill. Quit Wingman. Extract the ZIP and copy the `provider_fallback` folder into `%APPDATA%\ShipBit\WingmanAI\custom_skills` on Windows.
2. Reopen Wingman and enable **Provider fallback** on your assistant. Save provider keys in Wingman’s **Secrets**. For a local model, start its compatible server.
3. Say **“Open provider fallback setup.”** Use the private link in the dialog. It expires after 15 idle minutes.
4. Start with **Main** for conversations and tools. Add your preferred model first, then its backup. Choose **Preview changes → Apply reviewed changes → Activate saved setup**.
5. Ask **“Show provider fallback status for Main.”** Then make a normal request.

Both roles start off. **Support** covers background tasks such as summaries and memory, and affects all assistants. Leave it unchanged unless you have a compatible embedding endpoint. [Compare the roles](docs/MODEL-ROLES.md).

## When a provider fails

| Policy | What happens |
| --- | --- |
| **Credit exhaustion only** · default for new setups | An explicit out-of-credit response can send the request to an eligible backup. |
| **Provider availability** | Eligible temporary failures, such as rate limits, can also trigger a switch. |
| **Manual only** | You choose when to change providers. |

A timeout, an interrupted reply or a policy refusal stops the request. Check the result before asking again. **Any attempted route can incur charges.** Per-route settings and older profiles can behave differently. [Failure rules and costs](CONFIGURATION.md#fallback-and-billing).

If a voice reply is empty or stops mid-command, check the model’s reply limit. Waterfall rejects empty native replies and incomplete native tool calls. A second provider won’t repeat that request automatically.

After restoring credit, say **“Reset provider fallback exhaustion for Main.”** To remove Waterfall, use **Undo last setup** and activate the restored settings first. If the settings have changed, [restore your previous providers](CONFIGURATION.md#return-to-stock-providers) before disabling the skill.

<details>
<summary>Optional features and examples</summary>

- Say **“List available models for my route named backup.”** Substitute your own route ID.
- [Follow-up commands](CONFIGURATION.md#follow-up-commands) let compatible guides narrow a reply to a single choice or speak without a second provider call.
- [Context and reply limits](CONFIGURATION.md#optional-context-budgets) reserve room for tool results when a backup model has a smaller window.
- [Wailing Wilma](https://github.com/Fowlplaychiken/Wailing-Wilma) can share image-capable Main routes through the optional [vision connection](CONFIGURATION.md#optional-vision-connection). Installing Waterfall leaves screen capture off.
- Compare [conversation and tool trials](benchmarks/REPORT.md) and [background tasks](benchmarks/SUPPORT-REPORT.md). The results use small, AI-reviewed examples. They exclude speech and live gameplay.

</details>
