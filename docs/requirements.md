# Targeted Automatic Updater — original brief

The requirements this implementation was built against, kept verbatim so the
build can be checked against what was actually asked for. Where the
implementation deviates or defers, that is recorded in
[traceability.md](traceability.md) rather than by editing this document.

---

## Quick Solution Summary

The proposed solution is an internal information-monitoring and relevance-matching system.

It regularly checks a curated set of relevant internal topics such as SAP, regulatory, industry, and other approved sources for new or changed information. Relevant updates are compared with internal client, project, technology, and topic profiles to determine which projects or employees may be affected.

The system then creates a concise, source-backed update containing the key change, why it is relevant, the potentially affected project, and any recommended action. After an optional review step, the update is delivered through Microsoft Teams to the appropriate channel or recipients.

The main objective is to reduce manual research, identify relevant developments earlier and proactively in a clear non-overwhelming way, and ensure that useful information reaches the correct people without creating excessive notification noise.

## Non-Technical Requirements

### Business Value

* The solution must address a recurring need for monitoring external developments.
* It should reduce the time consultants spend manually checking information sources.
* It should help identify potential project or client impact earlier.
* It should provide clear and actionable information rather than generic news summaries.
* The expected value should justify the operating and AI-service costs.

### User Relevance

* Updates must be relevant to the recipient's projects, responsibilities, or areas of expertise.
* Users should receive only information they are authorized and expected to see.
* The system should avoid excessive or repetitive notifications.
* Users should be able to choose between immediate, daily, or weekly updates where appropriate.
* Users should be able to indicate that an update is irrelevant, already known, or incorrectly assigned.

### Information Quality

* Every update must identify its original source.
* The publication or update date should be visible.
* The reason why the information is considered relevant must be explained, however not extensively.
* Uncertain conclusions must be clearly marked.

### Usability

* Updates should be concise and understandable without opening several additional documents.
* Each update should clearly state what changed, why it matters, and what action may be required.
* The solution should fit into existing working practices, particularly Microsoft Teams, and in the best case in an approachable format such as the "instagram story like" update cards.
* Users should not require extensive training.
* The review and approval process should require minimal effort.
* The system should support both project-specific and topic-specific updates.

### Adoption

* The initial version should focus on one Competence Center or a limited user group.
* Users should be involved in defining relevant topics and notification rules.
* The system should complement existing research and communication processes rather than create a separate information silo.
* Feedback should be collected regularly during the pilot, maybe with a simple thumbs up/down or swipe right/left feedback surface.
* The value of the solution should be demonstrated through concrete examples.

### Reliability

* Users should be able to trust that important sources are checked according to the agreed schedule.
* Duplicate notifications should be avoided.
* Failed source checks or message deliveries should be visible to the responsible owner.
* The system should not present generated conclusions as confirmed facts.
* Important notifications should not depend solely on automated AI decisions.

### Cost and Effort

* The pilot should use a limited number of sources, projects, and users.
* AI usage and external service costs should be monitored, initially in a simple way.
* Expensive analysis should only be performed for potentially relevant information.

### Success Criteria

The pilot should be considered successful when:

* Most delivered updates are rated as relevant.
* Users identify useful information they would otherwise have found later or missed.
* Manual monitoring effort is measurably reduced.
* Duplicate and incorrect notifications remain limited.
* No unauthorized information is disclosed.
* The cost per useful update is acceptable.

## Requirements List

### 1. Data and Configuration

* Maintain a list of clients and associated projects.
* Store project context, including SAP products, modules, technologies, regulatory topics and responsible employees.
* Maintain a list of approved information sources with priorities and polling frequencies.
* Map projects to Teams channels, groups or users.
* Store access permissions for client- and project-specific information.

### 2. Source Monitoring

* Run automatically on a configurable schedule.
* Retrieve new or changed content from approved sources.
* Optionally support curated web search.
* Detect duplicates and previously processed content.
* Record publication date, source, URL and content version.

### 3. Relevance Matching

* Extract topics, products and affected components from each update.
* Match updates against client and project profiles.
* Calculate a relevance and urgency score.
* Explain why an update is relevant to a specific project.
* Suppress low-confidence or irrelevant results.

### 4. Review and Approval

* Provide a review queue for proposed notifications.
* Allow reviewers to approve, reject or edit updates.
* Require manual approval for sensitive or client-specific notifications.
* Support automatic publishing for approved high-confidence categories.

### 5. Microsoft Teams Delivery

* Send updates through a Teams Workflow webhook for the MVP.
* Support Teams Adaptive Cards or formatted channel messages.
* Include:
  * Update summary
  * Relevant client or project
  * Reason for the match
  * Recommended action
  * Source link
  * Publication date
  * Confidence level
* Support configurable immediate, daily or weekly delivery.
* Allow later migration to a Teams bot for personalized notifications.

### 6. Persistent Storage

* Store clients, projects, topics and source configurations.
* Store processed source items and content hashes.
* Store relevance matches and scores.
* Store approval and delivery status.
* Store user feedback.
* Prevent duplicate notifications.

For an MVP, SQLite is sufficient.

### 7. Security

* Keep API keys and credentials outside the source code.
* Enforce project-level access permissions before delivery.
* Treat external web content as untrusted input.
* Minimize the client information sent to external AI providers.
* Maintain an audit history of processing and notifications.

### 8. Feedback and Evaluation

* Allow users to mark updates as:
  * Relevant
  * Not relevant
  * Already known
  * Wrong project
  * Wrong recipient
* Track notification precision and user engagement.
* Use feedback to improve matching thresholds.

### 9. Operations

* Log successful and failed source checks.
* Retry temporary API and Teams delivery failures.
* Monitor AI usage and cost.
* Record which model and matching version produced each result.
* Allow failed or rejected items to be reprocessed.

## MVP Scope

* One Competence Center
* Five to ten projects
* One to three topics
* Three approved sources
* One scheduled run per week
* SQLite database
* Rules plus one LLM relevance-classification step
* Manual approval
* One Teams channel
* Teams Workflow webhook
* Basic relevant/not-relevant feedback

## MVP Success Criteria

* At least 70–80% of delivered updates are considered relevant.
* Duplicate notifications are avoided.
* No unauthorized client information is exposed.
* Review effort remains low.
* Users regularly read or act on the delivered updates.
* Cost per useful notification remains acceptable.

---

## Amendment, 2026-07-31

The LLM endpoint is **Azure OpenAI**, not Anthropic. Implemented as a selectable
provider (`TAU_PROVIDER=azure_openai|anthropic`) so relevance quality can be
compared between the two during the pilot using identical prompts and thresholds.
