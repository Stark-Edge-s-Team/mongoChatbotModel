# FlowTask — Comprehensive Database Collections Guide (Module-Wise)

This document provides a complete, easy-to-understand reference for **every database collection** in the FlowTask platform. It explains **why each collection exists**, **what data is stored inside it**, and **how the system uses it across different workflows**.

---

## Architecture Overview & Multi-Tenancy Principles

1. **Multi-Tenant Isolation**: Almost every operational collection contains a required `workspaceId` field, enforced at query and mutation time via `workspaceScopePlugin`. Queries and mutations cannot accidentally leak or cross tenant boundaries.
2. **Immutable Versioning**: Highly regulated business data (such as Attendance Policies and Leave Policies) use content-frozen version snapshots (`*Version` models). Editing a policy never silently reinterprets or mutates historical employee records.
3. **Double-Entry Ledgers & Event Sourcing**: Modules like Leave and Tracking utilize immutable event streams (`LeaveLedger`, `TaskAssignmentEvent`, `AttendanceEvent`) rather than bare mutable counters, guaranteeing auditability.

---

## Table of Contents

1. [Module 1: Workspace & Tenant Management](#module-1-workspace--tenant-management)
2. [Module 2: Identity, Authentication & Access Control (IAM & RBAC)](#module-2-identity-authentication--access-control-iam--rbac)
3. [Module 3: Projects, Tasks & Workflow Management](#module-3-projects-tasks--workflow-management)
4. [Module 4: Project Milestones & Financial Recognition](#module-4-project-milestones--financial-recognition)
5. [Module 5: Time Tracking & Employee Monitoring (Desktop & Productivity)](#module-5-time-tracking--employee-monitoring-desktop--productivity)
6. [Module 6: Attendance Management Module](#module-6-attendance-management-module)
7. [Module 7: Leave & Holiday Management Module](#module-7-leave--holiday-management-module)
8. [Module 8: Sales & Custom Sales Tabs Module](#module-8-sales--custom-sales-tabs-module)
9. [Module 9: Finance Module](#module-9-finance-module)
10. [Module 10: Communications, Notifications & Chat Integration](#module-10-communications-notifications--chat-integration)
11. [Module 11: Team Organization, Background Jobs & Reliability](#module-11-team-organization-background-jobs--reliability)

---

## Module 1: Workspace & Tenant Management

This module manages organization workspaces, user memberships, invites, and platform-level subscription plans.

### 1. `workspaces` (`Workspace`)
* **Purpose**: Represents an organization or company tenant in FlowTask.
* **Data Stored**:
  * `name`, `slug`, `logo`, `domain`: Organization branding and unique URL identifier.
  * `owner`: Reference to the `User` who created the workspace.
  * `timezone`: Authoritative workspace timezone (e.g., `Asia/Kolkata`, `America/New_York`) used to calculate attendance and work dates.
  * `settings`: Module toggles (Attendance, Leave, Time Tracking, Sales, Finance enabled/disabled).
  * `storageConfig`: External object storage bucket configuration (AWS S3, Cloudinary, Wasabi).
* **How It Is Used**: Read on every authenticated request to set workspace context (`req.workspaceId`). Updated when workspace admins modify organization settings.

### 2. `workspacememberships` (`WorkspaceMembership`)
* **Purpose**: Junction record defining a user's association with a specific workspace.
* **Data Stored**:
  * `workspace`: Reference to `Workspace`.
  * `user`: Reference to `User`.
  * `role`: User's workspace role (`Admin`, `Manager`, `HR`, `Employee`, or custom role ID).
  * `department`: One or more `Department` IDs assigned to the member.
  * `status`: Membership status (`active`, `invited`, `suspended`, `removed`).
  * `joinedAt`: Timestamp when the user joined the workspace.
* **How It Is Used**: Evaluated by authentication middleware to authorize workspace access. Invalidation of cached memberships triggers immediate access revocation.

### 3. `workspaceinvitations` (`WorkspaceInvitation`)
* **Purpose**: Tracks email invitations sent to prospective members to join a workspace.
* **Data Stored**:
  * `workspaceId`, `email`, `role`, `departmentId`: Pre-assigned configuration for the invited user.
  * `token`: Cryptographically secure invitation token sent via email.
  * `invitedBy`: Admin or manager who issued the invitation.
  * `status`: `pending`, `accepted`, `expired`, `cancelled`.
  * `expiresAt`: Expiration timestamp (typically 7–14 days).
* **How It Is Used**: Checked when an invitee clicks an invite link. Upon registration or login, converts into a `WorkspaceMembership` and sets status to `accepted`.

### 4. `workspacejoinrequests` (`WorkspaceJoinRequest`)
* **Purpose**: Manages self-service requests from users asking to join an existing workspace.
* **Data Stored**:
  * `workspaceId`, `user`: The requesting user and targeted workspace.
  * `status`: `pending`, `approved`, `rejected`.
  * `reviewedBy`, `reviewedAt`, `rejectionReason`: Audit metadata for admin decisions.
* **How It Is Used**: Displayed in the Admin/HR Join Requests dashboard (`/join-requests`). Approved requests trigger creation of a `WorkspaceMembership`.

### 5. `workspacesubscriptions` (`WorkspaceSubscription`)
* **Purpose**: Stores active subscription limits and billing tier details manually assigned by Super Admins.
* **Data Stored**:
  * `workspaceId`: Target workspace.
  * `plan`: Reference to the `Plan` collection.
  * `status`: `active`, `trialing`, `past_due`, `cancelled`.
  * `seatsAllocated`, `storageQuotaBytes`: Resource thresholds.
  * `validUntil`: Subscription expiry date.
* **How It Is Used**: Checked during member invitations and file uploads to prevent exceeding workspace seat and storage quotas.

### 6. `plans` (`Plan`)
* **Purpose**: Platform-wide catalog of subscription tiers available for Super Admin assignment.
* **Data Stored**:
  * `name`, `code`: Tier name (e.g., `Starter`, `Professional`, `Enterprise`).
  * `features`: Feature flag map (e.g., screenshot monitoring enabled, sales tab limits).
  * `maxUsers`, `maxStorageGb`: Default quota limits.
* **How It Is Used**: Managed via the Super Admin Dashboard. Referenced by `WorkspaceSubscription`.

### 7. `enterpriseinquiries` (`EnterpriseInquiry`)
* **Purpose**: Captures lead submissions from the "Contact Sales" / Enterprise inquiry public wizard.
* **Data Stored**:
  * `companyName`, `contactName`, `workEmail`, `phone`, `teamSize`, `requirements`.
  * `status`: `new`, `contacted`, `converted`, `archived`.
* **How It Is Used**: Written by public marketing forms. Read by Super Admins to initiate sales follow-ups.

### 8. `workspaceintegrationmappings` (`WorkspaceIntegrationMapping`)
* **Purpose**: Stores third-party system IDs and webhook bindings per workspace.
* **Data Stored**:
  * `workspaceId`, `provider`: `slack`, `hubspot`, `google_calendar`, etc.
  * `credentials`: Encrypted tokens, webhooks, or OAuth app IDs.
  * `settings`: Sync frequencies and channel mappings.
* **How It Is Used**: Queried by external integration background jobs when syncing data.

---

## Module 2: Identity, Authentication & Access Control (IAM & RBAC)

This module handles secure user authentication, active sessions, and fine-grained role-based permissions.

### 9. `users` (`User`)
* **Purpose**: Core user account entity across the FlowTask platform.
* **Data Stored**:
  * `email`, `password`: Unique login identifier and bcrypt-hashed password.
  * `name`, `avatar`, `phoneNumber`, `jobTitle`: Personal and professional details.
  * `isSuperAdmin`: Platform-level super administrator flag.
  * `isEmailVerified`, `status`: Account verification and status (`active`, `suspended`).
  * `passwordResetToken`, `passwordResetExpires`: Password recovery tokens.
* **How It Is Used**: Central user identity referenced by nearly all operational collections (`createdBy`, `assignee`, `user`).

### 10. `refreshsessions` (`RefreshSession`)
* **Purpose**: Manages long-lived JWT refresh token rotation and active device login sessions.
* **Data Stored**:
  * `userId`: Associated user.
  * `refreshTokenHash`: Hashed refresh token to prevent plaintext token leaks.
  * `userAgent`, `ipAddress`, `deviceType`: Device fingerprint.
  * `expiresAt`: Session expiration timestamp.
  * `revokedAt`: Revocation marker for logout or forced session termination.
* **How It Is Used**: Validated by `/api/auth/refresh-token` on each token refresh. Revoked on manual logout or password change.

### 11. `roles` (`Role`)
* **Purpose**: Defines custom and built-in permission sets for roles within a workspace.
* **Data Stored**:
  * `workspaceId`: Associated workspace (or null for platform system defaults).
  * `name`, `code`: e.g., `Admin`, `Project Manager`, `QA Lead`.
  * `permissions`: Array of permission keys (e.g., `task:create`, `leave:approve`, `finance:view`).
  * `isSystem`: Boolean indicating whether the role is non-deletable.
* **How It Is Used**: Resolved by authorization middleware (`hasPermission(...)`) to control access to backend endpoints.

### 12. `accessoverrides` (`AccessOverride`)
* **Purpose**: Single authoritative table for granular per-user, per-resource permission overrides.
* **Data Stored**:
  * `workspaceId`, `user`: Target user.
  * `resource`: Target resource (e.g., `sales_tab`, `finance_page`, `access_control`).
  * `resourceId`: Specific entity ID (or null for module-wide).
  * `actions`: Granted or denied actions (`['view', 'edit', 'delete', 'export']`).
  * `grantedBy`: Admin who assigned the override.
* **How It Is Used**: Checked after baseline role evaluation to provide fine-grained permissions without creating separate roles.

### 13. `accessauditlogs` (`AccessAuditLog`)
* **Purpose**: Immutable security audit trail recording permission and role alterations.
* **Data Stored**:
  * `workspaceId`, `actor`: User performing the security change.
  * `targetUser`, `targetResource`: Affected identity and entity.
  * `action`: `ROLE_ASSIGNED`, `OVERRIDE_GRANTED`, `OVERRIDE_REVOKED`.
  * `previousState`, `newState`: Before-and-after snapshots.
  * `ipAddress`, `timestamp`.
* **How It Is Used**: Displayed in the Admin Access Control Audit Log view for compliance and accountability.

### 14. `userpermissions` (`UserPermission`)
* **Purpose**: Legacy per-user permission flags (primarily used for legacy Finance page access toggles).
* **Data Stored**:
  * `user`, `workspace`: Linked user and workspace.
  * `canAccessFinance`, `canExportData`: Specific legacy boolean flags.
* **How It Is Used**: Read as a fallback check during finance page access resolution.

### 15. `permissionoverrides` (`PermissionOverride`)
* **Purpose**: Legacy granular action overrides table superseded by `AccessOverride`.
* **Data Stored**:
  * `workspaceId`, `roleId`, `permission`, `granted`.
* **How It Is Used**: Retained for backward compatibility during role migration.

---

## Module 3: Projects, Tasks & Workflow Management

This is the core task and project management module (Boards, Lists, Cards/Tasks, Subtasks, Comments, Attachments).

### 16. `boards` (`Board`)
* **Purpose**: Represents a Project or Kanban workflow board.
* **Data Stored**:
  * `workspaceId`, `department`: Workspace and department ownership.
  * `name`, `description`, `color`, `icon`: Board metadata.
  * `members`: List of users with board roles (`manager`, `member`, `viewer`).
  * `status`: `planning`, `in-progress`, `on-hold`, `completed`, `archived`.
  * `startDate`, `dueDate`: Scheduled timeline.
  * `budget`, `currency`: Financial estimates.
* **How It Is Used**: Container for lists and task cards. Serves as the primary unit of authorization for project workflows.

### 17. `lists` (`List`)
* **Purpose**: Represents columns/stages on a Kanban board (e.g., "To Do", "In Progress", "Code Review", "Done").
* **Data Stored**:
  * `workspaceId`, `board`: Parent board.
  * `title`: Stage name.
  * `order`: Integer sorting index for column layout.
  * `isCompletedStage`: Flag indicating whether cards in this list count as "completed".
* **How It Is Used**: Rendered as columns in Kanban and Workflow views. Reordered via drag-and-drop.

### 18. `cards` (`Card`)
* **Purpose**: Represents a Task or issue card (the core work item in FlowTask).
* **Data Stored**:
  * `workspaceId`, `board`, `list`: Location hierarchy.
  * `title`, `description`, `htmlDescription`: Task details and rich text.
  * `assignees`: Array of `User` IDs assigned to the task.
  * `priority`: `low`, `medium`, `high`, `urgent`.
  * `status`: Current status derived from list or custom state.
  * `startDate`, `dueDate`: Deadlines.
  * `estimatedHours`: Work estimate.
  * `loggedTime`: Embedded array of logged work records (`user`, `hours`, `minutes`, `date`, `description`).
  * `labels`: Associated `Label` IDs.
  * `order`: Position index within the column.
  * `isArchived`: Soft deletion / archival flag.
* **How It Is Used**: Created, updated, and moved across stages. Logged work from desktop tracking app links directly to this record.

### 19. `subtasks` (`Subtask`)
* **Purpose**: Level-1 subtasks belonging to a parent task card.
* **Data Stored**:
  * `workspaceId`, `task` (Card reference), `title`, `description`.
  * `assignees`: Users assigned to the subtask.
  * `completed`: Boolean completion toggle.
  * `dueDate`, `order`: Deadline and order.
  * `loggedTime`: Embedded array of time logged specifically on this subtask.
* **How It Is Used**: Enables fine-grained task breakdown. Checkmark toggles auto-update card progress percentages.

### 20. `subtasknanos` (`SubtaskNano`)
* **Purpose**: Level-2 micro-tasks (nano-tasks) nested underneath a `Subtask`.
* **Data Stored**:
  * `workspaceId`, `subtask`: Parent subtask reference.
  * `title`, `completed`, `assignees`, `loggedTime`, `order`.
* **How It Is Used**: Used in complex engineering workflows for checklist-level items under individual subtasks.

### 21. `cardmovements` (`CardMovement`)
* **Purpose**: Historical transition ledger recording each time a card moves between lists/stages.
* **Data Stored**:
  * `workspaceId`, `card`, `board`: Card and board references.
  * `fromList`, `toList`: Origin and destination list IDs.
  * `movedBy`: User who moved the card.
  * `durationMs`: Time spent in the origin stage.
  * `movedAt`: Timestamp.
* **How It Is Used**: Queried by the Analytics module to calculate velocity, cycle time, and bottleneck metrics.

### 22. `categories` (`Category`)
* **Purpose**: Project grouping categories (e.g., Internal, Client Work, R&D).
* **Data Stored**:
  * `workspaceId`, `name`, `color`, `description`.
* **How It Is Used**: Used for filtering and categorizing boards on the Projects Dashboard.

### 23. `labels` (`Label`)
* **Purpose**: Colored tags applied to cards for classification (e.g., "Bug", "Feature", "Backend").
* **Data Stored**:
  * `workspaceId`, `board` (or null for workspace-wide), `name`, `color`.
* **How It Is Used**: Displayed as color badges on task cards and used in search filters.

### 24. `comments` (`Comment`)
* **Purpose**: Collaboration comments and user discussions on task cards.
* **Data Stored**:
  * `workspaceId`, `card`: Associated task card.
  * `author`: Reference to `User`.
  * `content`, `htmlContent`: Comment text.
  * `mentions`: Array of `@mentioned` user IDs.
  * `isEdited`: Edit flag.
* **How It Is Used**: Displayed in the task activity drawer. Mentioning users triggers instant notifications.

### 25. `attachments` (`Attachment`)
* **Purpose**: Metadata for files uploaded to tasks, projects, or comments.
* **Data Stored**:
  * `workspaceId`, `card`, `board`: Linked entity.
  * `fileName`, `fileSize`, `mimeType`: File properties.
  * `storageKey`, `storageProvider`: S3 or Cloudinary storage path.
  * `uploadedBy`: Uploader ID.
  * `isDeleted`: Soft-delete flag.
* **How It Is Used**: Generates signed download URLs for secure file access.

### 26. `attachmentquarantines` (`AttachmentQuarantine`)
* **Purpose**: Holds file uploads flagged by security scanners or failed upload validations.
* **Data Stored**:
  * `workspaceId`, `storageKey`, `reason`: Detection reason (e.g., infected, invalid mime type).
  * `uploadedBy`, `quarantinedAt`.
* **How It Is Used**: Blocks dangerous or corrupted files from being accessed by team members.

### 27. `filedeletionjobs` (`FileDeletionJob`)
* **Purpose**: Queue for asynchronous background deletion of files from external cloud storage.
* **Data Stored**:
  * `storageKey`, `provider`, `attempts`, `status` (`pending`, `completed`, `failed`).
* **How It Is Used**: Processed by background worker to clean up S3/Wasabi objects when tasks or attachments are deleted.

### 28. `recurringtasks` (`RecurringTask`)
* **Purpose**: Configuration rules for tasks that repeat automatically.
* **Data Stored**:
  * `workspaceId`, `board`, `card`: Template card.
  * `scheduleType`: `daily`, `weekly`, `monthly`, `custom`.
  * `scheduleConfig`: Specific days of week, time of day, weekend-skipping options.
  * `nextRunAt`, `lastRunAt`, `isActive`.
* **How It Is Used**: Evaluated by a scheduled cron runner (`recurringTaskScheduler.js`) to clone and spawn new cards.

### 29. `recurrenceoccurrences` (`RecurrenceOccurrence`)
* **Purpose**: Deduplication log of tasks spawned by recurring schedules.
* **Data Stored**:
  * `recurringTaskId`, `scheduledDate`, `spawnedCardId`, `status`.
* **How It Is Used**: Ensures a recurring schedule never accidentally spawns duplicate cards for the same recurrence period.

### 30. `taskimports` (`TaskImport`)
* **Purpose**: Tracks batch task import operations from CSV, Excel, or third-party tools.
* **Data Stored**:
  * `workspaceId`, `user`, `board`, `fileName`.
  * `status`: `READY`, `PROCESSING`, `COMPLETED`, `FAILED`.
  * `rows`: Array of parsed rows, mapping errors, and created card IDs.
  * `processed`, `successful`, `failed`: Progress counts.
* **How It Is Used**: Allows large project imports to run asynchronously in chunks without browser timeouts.

### 31. `projectdropdownoptions` (`ProjectDropdownOption`)
* **Purpose**: Custom select options configurable per workspace or project.
* **Data Stored**:
  * `workspaceId`, `type`: `projectSource`, `billingType`, `technology`.
  * `value`, `label`, `displayOrder`, `isActive`, `isSystem`.
* **How It Is Used**: Populates dropdown menus in project creation and settings dialogs.

### 32. `versionhistories` (`VersionHistory`)
* **Purpose**: Stores historical edit revisions for rich-text descriptions and comments.
* **Data Stored**:
  * `workspaceId`, `entityType`: `card_description`, `comment`, `subtask_description`.
  * `entityId`, `versionNumber`, `content`, `htmlContent`, `editedBy`, `createdAt`.
* **How It Is Used**: Enables viewing revision history and restoring earlier versions of task descriptions.

### 33. `versionsequences` (`VersionSequence`)
* **Purpose**: Atomic counter providing monotonically increasing version numbers for optimistic concurrency.
* **Data Stored**:
  * `_id` (entity identifier), `workspaceId`, `value`.
* **How It Is Used**: Incremented atomically during concurrent updates to prevent lost edits.

### 34. `activities` (`Activity`)
* **Purpose**: Comprehensive activity stream recording all actions across the workspace.
* **Data Stored**:
  * `workspaceId`, `board`, `card`: Context hierarchy.
  * `user`: Performing user.
  * `type`: Action enum (`card_created`, `card_moved`, `comment_added`, `due_date_changed`, etc.).
  * `data`: Contextual payload (old value, new value, title).
* **How It Is Used**: Powers the real-time project Activity Feed and audit log tabs.

---

## Module 4: Project Milestones & Financial Recognition

This module coordinates project milestone deliverables with financial approval and revenue recognition.

### 35. `milestones` (`Milestone`)
* **Purpose**: Defines deliverables, deadlines, and billing milestones for a project.
* **Data Stored**:
  * `workspaceId`, `board`: Linked project.
  * `title`, `amountCents`, `approvedAmountCents`: Deliverable name and monetary value in cents.
  * `dueDate`, `order`: Timeline sequence.
  * `status`: `pending`, `active`, `in-progress`, `paid`.
  * `paidAt`, `revenueRecognizedAt`: Timestamps for financial settlement.
* **How It Is Used**: Displayed in project financial and milestone views to track contractual deliverables.

### 36. `milestoneapprovals` (`MilestoneApproval`)
* **Purpose**: Records client or management sign-offs for completed milestones.
* **Data Stored**:
  * `workspaceId`, `milestoneId`: Target milestone.
  * `approvedBy`, `approvedAt`: Approver information.
  * `amountApprovedCents`, `notes`: Sign-off details.
* **How It Is Used**: Required step before marking a milestone as payable or triggering revenue recognition.

### 37. `milestonerevenuerecognitions` (`MilestoneRevenueRecognition`)
* **Purpose**: Accounting ledger entry recognizing revenue upon milestone approval.
* **Data Stored**:
  * `workspaceId`, `milestoneId`, `boardId`.
  * `amountCents`, `recognizedAt`, `financialPeriod`: Period identifier (e.g., `2026-Q3`).
* **How It Is Used**: Queried by executive dashboards to generate GAAP/revenue recognition reports.

---

## Module 5: Time Tracking & Employee Monitoring (Desktop & Productivity)

This module handles the FlowTask Desktop App integration: work session recording, screenshot captures, idle detection, and productivity analytics.

### 38. `trackingpolicies` (`TrackingPolicy`)
* **Purpose**: Configuration defining screenshot capture intervals and monitoring rules for a workspace or department.
* **Data Stored**:
  * `workspaceId`: Associated workspace.
  * `enabled`, `monitoringEnabled`: Master kill-switches.
  * `intervalSeconds`: Screenshot frequency (default 600 seconds / 10 minutes).
  * `idleThresholdSeconds`: Idle time before pausing (default 60 seconds).
  * `blur`: Whether screenshots must be blurred before upload (privacy compliance).
  * `personalPauseEnabled`: Allows employees to pause tracking for personal breaks.
* **How It Is Used**: Downloaded by the Desktop App at session start and periodically verified via heartbeats.

### 39. `worksessions` (`WorkSession`)
* **Purpose**: Central record of a continuous tracking session initiated by the Desktop App.
* **Data Stored**:
  * `workspaceId`, `user`: Tracked employee.
  * `startedAt`, `endedAt`: Session boundaries.
  * `status`: `RUNNING`, `PAUSED`, `CLOSED`.
  * `segments`: Sub-intervals linked either to a Task/Project (`kind: TASK`, `task: CardId`) or an Agenda (`kind: INDIVIDUAL`, `agenda: TrackingAgendaId`).
  * `loggedTimeResults`: Auto-log posting outcomes (`POSTED`, `REVIEW`, `UNAVAILABLE`).
* **How It Is Used**: Powers the List View Teams (`/list-view/teams`) date cells (Green = project time, Orange = agenda time).

### 40. `activityintervals` (`ActivityInterval`)
* **Purpose**: High-resolution 1-minute blocks recording employee keyboard and mouse activity.
* **Data Stored**:
  * `workspaceId`, `user`, `session`: Associated WorkSession.
  * `startedAt`, `endedAt`: 1-minute window.
  * `keyboardScore`, `mouseScore`: Activity percentages (0–100%).
  * `activeWindow`: Foreground application title and process name.
  * `isIdle`: Boolean flag indicating no user input during the interval.
* **How It Is Used**: Aggregated to display productivity percentages and activity graphs on the tracking timeline.

### 41. `trackingscreenshots` (`TrackingScreenshot`)
* **Purpose**: Metadata and storage pointers for screenshots captured by the Desktop App.
* **Data Stored**:
  * `workspaceId`, `user`, `session`: Context.
  * `storageKey`, `storageBucket`, `storageProvider`: Cloud storage location.
  * `thumbnail`: Sub-document with low-resolution preview image storage details.
  * `blurred`: Whether the screenshot was blurred.
  * `capturedAt`: Exact capture timestamp.
  * `expiresAt`: TTL date for automatic cold-storage purging based on retention policy.
* **How It Is Used**: Displayed in the Manager Screenshot Gallery (`/time-tracking`). Signed URLs are generated on demand.

### 42. `trackingdevices` (`TrackingDevice`)
* **Purpose**: Registers desktop client machines used by employees.
* **Data Stored**:
  * `workspaceId`, `user`: Device owner.
  * `machineId`, `hostname`, `platform`, `appVersion`: System specs and FlowTask Desktop release.
  * `lastActiveAt`: Heartbeat timestamp.
* **How It Is Used**: Ensures licenses/policies match desktop versions and prevents unauthorized devices from uploading data.

### 43. `trackingcaptureleases` (`TrackingCaptureLease`)
* **Purpose**: Distributed lock preventing an employee from running simultaneous tracking sessions across multiple machines.
* **Data Stored**:
  * `workspaceId`, `user`, `device`: Leaseholder.
  * `expiresAt`: Lock expiry (refreshed by desktop heartbeat every 30 seconds).
* **How It Is Used**: Checked before starting a session. If a user logs into a second PC, the earlier session is halted gracefully.

### 44. `trackingcaptureanchors` (`TrackingCaptureAnchor`)
* **Purpose**: Security tokens validating that desktop heartbeats and uploads belong to an authorized active session.
* **Data Stored**:
  * `workspaceId`, `user`, `device`, `id`, `expiresAt`.
* **How It Is Used**: Desktop app provides this anchor with every screenshot upload to prevent spoofed uploads.

### 45. `trackingstoragelabels` (`TrackingStorageLabel`)
* **Purpose**: Hierarchical storage path definitions for partitioning screenshots on disk or S3.
* **Data Stored**:
  * `workspaceId`, `kind`: `workspace`, `department`, `user`.
  * `ownerId`, `label`: Directory segment name.
* **How It Is Used**: Organizes multi-terabyte screenshot archives into structured cloud folder paths.

### 46. `trackingagendas` (`TrackingAgenda`)
* **Purpose**: Non-project tracking categories (e.g., "Learning", "Team Meeting", "Internal Admin").
* **Data Stored**:
  * `workspaceId`, `title`, `normalizedTitle`, `createdBy`, `archivedAt`.
* **How It Is Used**: Rendered as options in the Desktop App timer when employees work on non-ticketed tasks. Displayed as the **Orange indicator** in `/list-view/teams`.

### 47. `taskassignmentevents` (`TaskAssignmentEvent`)
* **Purpose**: Immutable audit stream recording task assignments during work sessions.
* **Data Stored**:
  * `workspaceId`, `eventId`, `task`, `user`, `actor`, `type`: `ASSIGNED`, `UNASSIGNED`.
  * `at`: Timestamp.
* **How It Is Used**: Provides authoritative historical proof of task ownership, surviving even if a task is subsequently deleted.

### 48. `trackinggeneratedreports` (`TrackingGeneratedReport`)
* **Purpose**: Caches generated time tracking workbooks and analytics spreadsheets.
* **Data Stored**:
  * `workspaceId`, `requestedBy`, `status`, `reportType`, `storageKey`, `filters`, `expiresAt`.
* **How It Is Used**: Allows users to download large compiled Excel/CSV reports without keeping heavy files in memory.

---

## Module 6: Attendance Management Module

This module governs daily attendance, punch-in/out shifts, geofenced office locations, WFH overrides, and regularizations.

### 49. `attendancedays` (`AttendanceDay`)
* **Purpose**: Authoritative daily business record for each employee and date.
* **Data Stored**:
  * `workspaceId`, `user`, `workDateKey`: Date string formatted as `YYYY-MM-DD` in workspace timezone.
  * `presenceState`: `NOT_STARTED`, `PRESENT`, `HALF_PRESENT`, `ABSENT`, `MISSING_CHECKOUT`.
  * `punctualityState`: `ON_TIME`, `LATE`, `EARLY_EXIT`, `LATE_AND_EARLY_EXIT`.
  * `leaveState`: `NONE`, `FULL_LEAVE`, `HALF_LEAVE_FIRST`, `HALF_LEAVE_SECOND`, `SHORT_LEAVE`.
  * `workedMinutes`, `expectedWorkingMinutes`, `lateMinutes`, `earlyExitMinutes`.
  * `firstCheckInAt`, `lastCheckOutAt`: Punch timestamps.
  * `workMode`: `OFFICE`, `WFH`, `HYBRID`, `FIELD`.
  * `policyVersion`, `shift`: References to frozen policy documents in effect for that date.
* **How It Is Used**: The core record displayed in My Attendance (`/attendance/my`) and Team Attendance (`/attendance/team`).

### 50. `attendancesessions` (`AttendanceSession`)
* **Purpose**: Concrete punch-in / punch-out intervals within a single work day.
* **Data Stored**:
  * `workspaceId`, `user`, `attendanceDay`: Parent day.
  * `checkInAt`, `checkOutAt`: Punch timestamps.
  * `checkInLocation`, `checkOutLocation`: GPS coordinates, accuracy, geofence match.
  * `checkInIp`, `checkOutIp`: Network address.
  * `checkInSource`: `WEB`, `DESKTOP`, `MOBILE`, `BIOMETRIC`, `ADMIN_OVERRIDE`.
* **How It Is Used**: Created when user clicks "Punch In" or "Punch Out". Aggregated by the attendance engine into the parent `AttendanceDay`.

### 51. `attendancepolicies` (`AttendancePolicy`)
* **Purpose**: Master entity configuring attendance rules (shifts, late limits, grace periods).
* **Data Stored**:
  * `workspaceId`, `name`, `description`, `isDefault`, `currentVersion`: Pointer to latest `AttendancePolicyVersion`.
* **How It Is Used**: Managed via `/attendance/settings/policy`. Referenced by employee profiles.

### 52. `attendancepolicyversions` (`AttendancePolicyVersion`)
* **Purpose**: Content-frozen snapshot of attendance rules published at a given point in time.
* **Data Stored**:
  * `policy`: Reference to parent `AttendancePolicy`.
  * `versionNumber`, `effectiveAt`: Publishing timestamp.
  * `rules`: Snapshot of grace periods (e.g., 15 mins), half-day thresholds (e.g., minimum 240 mins), auto-checkout policies.
* **How It Is Used**: Referenced by `AttendanceDay.policyVersion` so that changing an attendance policy today never retroactively alters attendance records from last month.

### 53. `attendanceshifts` (`AttendanceShift`)
* **Purpose**: Defines standard shift schedules (e.g., Morning Shift 9:00 AM – 6:00 PM).
* **Data Stored**:
  * `workspaceId`, `name`, `code`, `startTime`, `endTime` (e.g., `"09:00"`, `"18:00"`).
  * `minimumFullDayMinutes`, `minimumHalfDayMinutes`.
  * `isOvernight`: Handles shifts crossing midnight boundaries.
* **How It Is Used**: Evaluated against employee check-in times to compute late arrivals and early departures.

### 54. `attendanceshiftassignments` (`AttendanceShiftAssignment`)
* **Purpose**: Assigns specific shifts to users or departments with effective date windows.
* **Data Stored**:
  * `workspaceId`, `user`, `department`, `shift`: Target entity and shift.
  * `effectiveFrom`, `effectiveTo`: Assignment validity window.
* **How It Is Used**: Looked up by the attendance engine when determining which shift rules apply to an employee on a given date.

### 55. `attendanceevents` (`AttendanceEvent`)
* **Purpose**: Append-only immutable event stream of raw punch actions.
* **Data Stored**:
  * `workspaceId`, `user`, `type`: `PUNCH_IN`, `PUNCH_OUT`, `BREAK_START`, `BREAK_END`, `SYSTEM_AUTO_CHECKOUT`.
  * `timestamp`, `metadata`: Device, coordinates, IP.
* **How It Is Used**: Provides an unalterable audit log for labor compliance and dispute resolution.

### 56. `attendancelocations` (`AttendanceLocation`)
* **Purpose**: Geofenced physical office locations where employees are permitted to check in.
* **Data Stored**:
  * `workspaceId`, `name`, `address`.
  * `coordinates`: Latitude and longitude GeoJSON point.
  * `radiusMeters`: Geofence radius (e.g., 100 meters).
  * `allowedIps`: Whitelisted office Wi-Fi IP ranges.
* **How It Is Used**: Validates device coordinates during punch-in. If outside radius and mode is OFFICE, the punch is rejected or flagged.

### 57. `attendancememberprofiles` (`AttendanceMemberProfile`)
* **Purpose**: Per-employee attendance configuration profile.
* **Data Stored**:
  * `workspaceId`, `user`: Associated employee.
  * `assignedLocation`: Primary office location.
  * `defaultWorkMode`: `OFFICE`, `WFH`, `HYBRID`, `FIELD`.
  * `geofenceEnforced`: Flag to enforce or waive geofence checks.
* **How It Is Used**: Read at punch-in time to apply employee-specific rules.

### 58. `attendanceofficehoursoverrides` (`AttendanceOfficeHoursOverride`)
* **Purpose**: Special temporary schedule adjustments (e.g., Summer hours: 8:00 AM – 4:00 PM).
* **Data Stored**:
  * `workspaceId`, `targetType`: `WORKSPACE`, `DEPARTMENT`, `USER`.
  * `targetId`, `startDate`, `endDate`, `startTime`, `endTime`, `graceMinutes`.
* **How It Is Used**: Overrides default shift hours during the specified date window.

### 59. `attendanceregularizations` (`AttendanceRegularization`)
* **Purpose**: Formal requests submitted by employees to fix missed punches, late arrivals, or check-out failures.
* **Data Stored**:
  * `workspaceId`, `user`, `attendanceDay`: Target day.
  * `requestType`: `MISSED_CHECK_IN`, `MISSED_CHECK_OUT`, `LATE_EXCUSE`, `STATUS_CORRECTION`.
  * `proposedCheckIn`, `proposedCheckOut`, `reason`: Employee justification.
  * `status`: `PENDING`, `APPROVED`, `REJECTED`, `CANCELLED`.
* **How It Is Used**: Rendered in the Attendance Approvals queue (`/attendance/approvals`). Once approved, re-triggers day evaluation.

### 60. `attendanceapprovals` (`AttendanceApproval`)
* **Purpose**: Approver decisions recorded for attendance regularizations.
* **Data Stored**:
  * `workspaceId`, `regularizationId`, `approver`: Reviewing manager/HR.
  * `decision`: `APPROVED`, `REJECTED`.
  * `comments`, `decidedAt`.
* **How It Is Used**: Updates the `AttendanceRegularization` and recalculates the employee's `AttendanceDay`.

### 61. `attendanceworkbreaks` (`AttendanceWorkBreak`)
* **Purpose**: Tracks breaks taken during the work day (Lunch, Tea, Personal).
* **Data Stored**:
  * `workspaceId`, `session`: Associated AttendanceSession.
  * `type`: `LUNCH`, `TEA`, `PERSONAL`, `OFFICIAL`.
  * `startedAt`, `endedAt`, `durationMinutes`.
* **How It Is Used**: Deducted from total punch time to calculate net worked minutes.

### 62. `attendanceworkmodeoverrides` (`AttendanceWorkModeOverride`)
* **Purpose**: Long-term work mode adjustments for an employee (e.g., approved for permanent WFH).
* **Data Stored**:
  * `workspaceId`, `user`, `workMode`: `WFH`, `FIELD`, `HYBRID`.
  * `effectiveFrom`, `effectiveTo`, `reason`, `approvedBy`.
* **How It Is Used**: Evaluated before standard shift rules to determine if location verification is required.

### 63. `attendanceworkmodedateoverrides` (`AttendanceWorkModeDateOverride`)
* **Purpose**: Single-date work mode allowance (e.g., "Allow WFH on Nov 25th due to bad weather").
* **Data Stored**:
  * `workspaceId`, `user`, `dateKey`, `workMode`, `reason`.
* **How It Is Used**: Overrides normal office attendance requirement for that single day.

### 64. `attendanceworkmodeschedulerules` (`AttendanceWorkModeScheduleRule`)
* **Purpose**: Recurring work mode schedules (e.g., Hybrid schedule: Office Mon-Wed, WFH Thu-Fri).
* **Data Stored**:
  * `workspaceId`, `user`, `daysOfWeek` (array `[1, 2, 3]`), `workMode`.
* **How It Is Used**: Used by the daily attendance resolver to automatically assign the day's work mode.

### 65. `wfhrequests` (`WfhRequest`)
* **Purpose**: Formal WFH application submitted by employees requiring manager approval.
* **Data Stored**:
  * `workspaceId`, `user`, `startDate`, `endDate`, `reason`, `status`.
  * `approvedBy`, `reviewedAt`.
* **How It Is Used**: When approved, automatically writes corresponding `AttendanceWorkModeDateOverride` records.

---

## Module 7: Leave & Holiday Management Module

This module governs leave types, accrual buckets, double-entry balance ledgers, holiday calendars, and approval chains.

### 66. `leaverequests` (`LeaveRequest`)
* **Purpose**: Central leave application submitted by an employee.
* **Data Stored**:
  * `workspaceId`, `user`: Applicant.
  * `leaveType`: Reference to `LeaveType`.
  * `startDate`, `endDate`: Leave duration.
  * `totalDays`: Computed leave days.
  * `reason`, `supportingDocuments`: Notes and medical certificates.
  * `status`: `PENDING`, `APPROVED`, `REJECTED`, `CANCELLED`, `CANCELLATION_REQUESTED`.
  * `requesterDepartmentIds`: Frozen snapshot of employee departments at submission time.
* **How It Is Used**: Managed via My Leave (`/leave/my`) and Leave Approvals (`/leave/approvals`).

### 67. `leaverequestdays` (`LeaveRequestDay`)
* **Purpose**: Date-by-date breakdown of a leave request joined with the calendar engine.
* **Data Stored**:
  * `workspaceId`, `leaveRequest`, `user`, `dateKey`.
  * `dayType`: `FULL_DAY`, `HALF_DAY_FIRST_HALF`, `HALF_DAY_SECOND_HALF`, `SHORT_LEAVE`.
  * `isWorkingDay`, `isHoliday`, `isWeeklyOff`: Classification result.
  * `deductionUnits`: Leave quota deducted (e.g., `1.0`, `0.5`, `0.0` for sandwiched holidays).
* **How It Is Used**: Slices multi-day requests into individual dates to update calendar overlays and attendance presence states.

### 68. `leavetypes` (`LeaveType`)
* **Purpose**: Catalog of available leave categories.
* **Data Stored**:
  * `workspaceId`, `name`, `code`: e.g., Casual Leave (`CL`), Sick Leave (`SL`), Maternity Leave (`ML`).
  * `category`: `PAID`, `UNPAID`, `SPECIAL`, `SHORT_LEAVE`.
  * `color`: Hex code for calendar UI display.
  * `isActive`: Availability toggle.
* **How It Is Used**: Populates leave selection menus. Referenced across all leave ledgers and policy rules.

### 69. `leavepolicies` (`LeavePolicy`)
* **Purpose**: Top-level policy container defining annual quotas and eligibility.
* **Data Stored**:
  * `workspaceId`, `name`, `description`, `isDefault`, `currentVersion`: Pointer to `LeavePolicyVersion`.
* **How It Is Used**: Created and edited in `/leave/settings/policies`.

### 70. `leavepolicyversions` (`LeavePolicyVersion`)
* **Purpose**: Content-frozen rules defining accruals, carryover limits, and sandwich rules.
* **Data Stored**:
  * `policy`: Parent policy.
  * `versionNumber`, `effectiveAt`: Snapshot publication details.
  * `leaveTypeRules`: Array containing per-type allowances (e.g., 12 days/year, max carry forward 5 days, probation restriction).
  * `sandwichRules`: Configuration on whether holidays between leaves count as leave.
* **How It Is Used**: Consulted during leave submissions and automated monthly accrual jobs.

### 71. `leavepolicyassignments` (`LeavePolicyAssignment`)
* **Purpose**: Maps policies to employee groups, departments, or individual workers.
* **Data Stored**:
  * `workspaceId`, `policy`: Target policy.
  * `assignmentType`: `ALL_EMPLOYEES`, `DEPARTMENT`, `CUSTOM_USERS`.
  * `targetIds`: Associated department or user IDs.
* **How It Is Used**: Resolves which leave policy governs an employee upon onboarding or department transfer.

### 72. `leaveemployeeprofiles` (`LeaveEmployeeProfile`)
* **Purpose**: Per-employee leave setup (joining date, probation status, customized quotas).
* **Data Stored**:
  * `workspaceId`, `user`, `joiningDate`, `isProbation`, `probationEndDate`.
  * `customQuotas`: Optional manual overrides to default annual allotments.
* **How It Is Used**: Used by accrual jobs to calculate prorated leave quotas for new joiners.

### 73. `leaveaccrualbuckets` (`LeaveAccrualBucket`)
* **Purpose**: Yearly/monthly quota storage bucket per employee per leave type.
* **Data Stored**:
  * `workspaceId`, `user`, `leaveType`, `year`.
  * `credited`, `used`, `pending`, `expired`, `balance`: Live balance indicators.
* **How It Is Used**: Displayed in the Leave Dashboard balance cards. Checked before allowing an employee to submit a request.

### 74. `leaveledgers` (`LeaveLedger`)
* **Purpose**: Double-entry transactional ledger tracking every leave credit, debit, and adjustment.
* **Data Stored**:
  * `workspaceId`, `user`, `leaveType`.
  * `transactionType`: `CREDIT_ANNUAL`, `CREDIT_MONTHLY_ACCRUAL`, `DEBIT_REQUEST`, `REVERSAL_CANCELLATION`, `EXPIRY_CARRYOVER`.
  * `units`: Decimal number of days credited or debited.
  * `referenceId`: Linked `LeaveRequest` or background job ID.
  * `balanceAfter`: Balance snapshot after transaction.
* **How It Is Used**: Provides an unalterable financial-grade audit trail of leave balances. Balances can be recalculated by summing ledger entries.

### 75. `leaveapprovals` (`LeaveApproval`)
* **Purpose**: Individual approver steps in a leave request's approval chain.
* **Data Stored**:
  * `workspaceId`, `leaveRequest`: Target request.
  * `stepOrder`: e.g., Step 1 = Reporting Manager, Step 2 = HR Head.
  * `approverUser`, `status`: `PENDING`, `APPROVED`, `REJECTED`, `SKIPPED`.
  * `decisionAt`, `comments`.
* **How It Is Used**: Drives the multi-level approval pipeline. Once all steps approve, the leave is finalized.

### 76. `leaveapprovalworkflows` (`LeaveApprovalWorkflow`)
* **Purpose**: Configures approval routing rules (e.g., Manager first, then HR).
* **Data Stored**:
  * `workspaceId`, `name`, `steps`: Array of approver roles and levels.
  * `autoApproveAfterDays`: Escalation timeout.
* **How It Is Used**: Applied to incoming leave requests to generate individual `LeaveApproval` rows.

### 77. `leaveevents` (`LeaveEvent`)
* **Purpose**: Audit stream of leave actions for logging and webhook dispatch.
* **Data Stored**:
  * `workspaceId`, `leaveRequest`, `actor`, `type`: `APPLIED`, `APPROVED`, `CANCELLED`, `REJECTED`.
  * `timestamp`, `details`.
* **How It Is Used**: Feeds notifications and Slack/Email broadcast pipelines.

### 78. `holidays` (`Holiday`)
* **Purpose**: Catalog of public, religious, and company holidays.
* **Data Stored**:
  * `workspaceId`, `name`, `date`: Date of the holiday.
  * `type`: `MANDATORY`, `OPTIONAL`, `RESTRICTED`.
  * `applicableDepartments`: Department scope (empty for company-wide).
* **How It Is Used**: Displayed in company calendars and accounted for by the attendance/leave calculation engines as non-working days.

### 79. `workcalendars` (`WorkCalendar`)
* **Purpose**: Workspace- or department-level weekly working pattern (no hardcoded Monday–Friday assumptions).
* **Data Stored**:
  * `workspaceId`, `departmentId` (null for workspace base).
  * `weeklyPattern`: Day-of-week booleans (`sunday: false, monday: true, ..., saturday: false`).
* **How It Is Used**: Consulted by calendar engines to evaluate whether any given date is an official working day.

### 80. `workcalendarrules` (`WorkCalendarRule`)
* **Purpose**: Generic recurring nth-weekday rules (e.g., "2nd & 4th Saturday = Off, 1st & 3rd Saturday = Working").
* **Data Stored**:
  * `workspaceId`, `dayOfWeek`: Saturday (`6`).
  * `occurrence`: `FIRST`, `SECOND`, `THIRD`, `FOURTH`, `LAST`.
  * `isWorking`: Boolean toggle.
* **How It Is Used**: Evaluated dynamically for any calendar date to override the base weekly pattern.

### 81. `workcalendardateoverrides` (`WorkCalendarDateOverride`)
* **Purpose**: One-off corrections for single dates (Special Working Day or Special Off Day).
* **Data Stored**:
  * `workspaceId`, `dateKey`, `type`: `SPECIAL_WORKING_DAY`, `SPECIAL_OFF_DAY`, `reason`.
* **How It Is Used**: Allows management to declare emergency holidays or compensatory working days without altering the global holiday calendar.

---

## Module 8: Sales & Custom Sales Tabs Module

This module provides custom spreadsheet-like views, deals tracking, custom columns, and alert triggers.

### 82. `salesrows` (`SalesRow`)
* **Purpose**: Represents an individual sales record, lead, or client deal.
* **Data Stored**:
  * `workspaceId`, `leadName`, `clientName`, `dealValue`, `currency`.
  * `status`: `lead`, `contacted`, `proposal_sent`, `negotiation`, `won`, `lost`.
  * `assignedTo`: Sales representative.
  * `customFields`: Dynamic key-value pairs matching configured `SalesColumn` fields.
* **How It Is Used**: Displayed in the Sales table (`/sales`). Edited in-line like a spreadsheet.

### 83. `salescolumns` (`SalesColumn`)
* **Purpose**: Custom column schema definitions for the sales spreadsheet.
* **Data Stored**:
  * `workspaceId`, `name`, `key`, `type`: `text`, `number`, `currency`, `date`, `select`, `user`.
  * `order`, `isRequired`, `isSystem`, `options`: For dropdown columns.
* **How It Is Used**: Dynamically renders table headers, validation rules, and input controls in the Sales module.

### 84. `salestabs` (`SalesTab`)
* **Purpose**: Saved custom views/tabs in the Sales module with specific filter presets.
* **Data Stored**:
  * `workspaceId`, `name`, `creator`: Owner.
  * `filters`: Saved filter criteria (e.g., `dealValue > 50000`, `status = won`).
  * `visibleColumns`, `sortOrder`: Visual configuration.
  * `alertConfig`: Watcher rules for automated notifications.
* **How It Is Used**: Rendered as tab navigation buttons across the top of the Sales page.

### 85. `salestabwatchstates` (`SalesTabWatchState`)
* **Purpose**: Baseline state tracking for the watch-alert engine to detect deal status changes without spamming users.
* **Data Stored**:
  * `workspaceId`, `savedTab`, `salesRow`, `matched`: Whether the row currently satisfies the tab filters.
  * `lastCheckedAt`.
* **How It Is Used**: Checked upon sales row updates: if a deal changes and newly matches a watched tab, fires an alert.

### 86. `salestabalertevents` (`SalesTabAlertEvent`)
* **Purpose**: De-duplicated alert notifications generated by the sales watch engine.
* **Data Stored**:
  * `workspaceId`, `savedTab`, `salesRow`, `dedupeKey`, `recipient`, `status`: `PENDING`, `SENT`.
* **How It Is Used**: Processed by the delivery service to send in-app or Slack alerts when high-value leads are updated.

### 87. `salesdropdownoptions` (`SalesDropdownOption`)
* **Purpose**: Selectable values for sales dropdown columns (e.g., Lead Sources: "Google", "LinkedIn", "Referral").
* **Data Stored**:
  * `workspaceId`, `columnKey`, `value`, `label`, `color`.
* **How It Is Used**: Populates dropdown menus in sales rows.

### 88. `salespermissions` (`SalesPermission`)
* **Purpose**: Legacy permissions matrix for the Sales module (superseded by `AccessOverride`).
* **Data Stored**:
  * `workspaceId`, `user`, `canViewRevenue`, `canExport`, `canDeleteRows`.
* **How It Is Used**: Evaluated for role-based column masking and export restrictions.

### 89. `salesuserpreferences` (`SalesUserPreference`)
* **Purpose**: Per-user UI state (e.g., column widths, pinned columns, hidden columns).
* **Data Stored**:
  * `workspaceId`, `user`, `pinnedColumns`, `columnWidths`, `pageSize`.
* **How It Is Used**: Restores the user's customized table layout upon revisiting the Sales page.

### 90. `salesactivitylogs` (`SalesActivityLog`)
* **Purpose**: Historical audit trail recording edits to sales deals.
* **Data Stored**:
  * `workspaceId`, `salesRow`, `actor`, `changes`: Before-and-after field diffs.
  * `createdAt`.
* **How It Is Used**: Shown in the deal detail sidebar to inspect edit history.

---

## Module 9: Finance Module

This module manages executive finance dashboards, budget tracking, and custom financial reporting pages.

### 91. `financepages` (`FinancePage`)
* **Purpose**: Custom financial reporting pages created by Admins/Managers.
* **Data Stored**:
  * `workspaceId`, `title`, `description`, `createdBy`.
  * `selectedColumns`: Visible metrics (Billable Hours, Revenue, Cost, Margins).
  * `defaultFilters`: Predefined department, project, or date filters.
  * `allowedRoles`, `allowedUsers`: Access permissions.
* **How It Is Used**: Displayed in the Finance module (`/finance`) sub-navigation to present scoped financial views.

---

## Module 10: Communications, Notifications & Chat Integration

This module manages in-app notifications, user reminders, company bulletins, Slack integrations, and chat deliveries.

### 92. `notifications` (`Notification`)
* **Purpose**: In-app notifications delivered to team members.
* **Data Stored**:
  * `workspaceId`, `recipient`: Target user.
  * `sender`: Initiating user.
  * `type`: `task_assigned`, `comment_mention`, `leave_approved`, `attendance_alert`.
  * `title`, `message`, `link`: Target URL for navigation.
  * `isRead`, `readAt`: Read status.
* **How It Is Used**: Powers the notification bell popover (`99+`) and real-time Socket.io desktop alerts.

### 93. `reminders` (`Reminder`)
* **Purpose**: Scheduled task and client follow-up reminders.
* **Data Stored**:
  * `workspaceId`, `user`: Reminder owner.
  * `title`, `notes`, `dueDateTime`: Alert time.
  * `targetType`: `TASK`, `CLIENT`, `PERSONAL`.
  * `targetId`: Linked card or client ID.
  * `status`: `PENDING`, `DISMISSED`, `SNOOZED`.
* **How It Is Used**: Evaluated by a background worker to fire notifications when `dueDateTime` arrives.

### 94. `announcements` (`Announcement`)
* **Purpose**: Company-wide or department-wide bulletins and broadcasts.
* **Data Stored**:
  * `workspaceId`, `title`, `content`, `author`.
  * `targetDepartments`: Target audience (empty for all).
  * `isPinned`, `expiresAt`.
* **How It Is Used**: Displayed prominently on the Home Page and Announcements noticeboard.

### 95. `slackworkspaces` (`SlackWorkspace`)
* **Purpose**: OAuth credentials and bot tokens for connected Slack workspaces.
* **Data Stored**:
  * `workspaceId`, `teamId`, `teamName`, `accessToken`, `botUserId`, `incomingWebhookUrl`.
* **How It Is Used**: Authenticates FlowTask's Slack bot to dispatch notifications into Slack channels.

### 96. `slackusers` (`SlackUser`)
* **Purpose**: Maps FlowTask user accounts to their corresponding Slack member IDs.
* **Data Stored**:
  * `workspaceId`, `flowTaskUserId`, `slackUserId`, `slackEmail`.
* **How It Is Used**: Directs task assignment and mention notifications directly to the correct user's Slack DM.

### 97. `slacknotifications` (`SlackNotification`)
* **Purpose**: Delivery queue for outgoing Slack messages.
* **Data Stored**:
  * `workspaceId`, `channel`, `messagePayload`, `status` (`queued`, `sent`, `failed`), `attempts`.
* **How It Is Used**: Managed by background worker with exponential backoff to handle Slack API rate limits.

### 98. `slackanalytics` (`SlackAnalytics`)
* **Purpose**: Aggregates metrics on Slack message delivery and interactions.
* **Data Stored**:
  * `workspaceId`, `date`, `totalSent`, `failedCount`, `interactionCount`.
* **How It Is Used**: Monitored in Admin Settings to verify integration health.

### 99. `leavereportingdeliveries` (`LeaveReportingDelivery`)
* **Purpose**: Delivery state for daily automated attendance and leave summaries posted to chat channels.
* **Data Stored**:
  * `workspaceId`, `dateKey`, `channelId`, `status`, `deliveredAt`.
* **How It Is Used**: Prevents duplicate daily attendance summary reports from being posted to Slack/Teams channels.

### 100. `reportingdirectorystates` (`ReportingDirectoryState`)
* **Purpose**: Caches team directory structures for chat bot automated reporting pipelines.
* **Data Stored**:
  * `workspaceId`, `snapshotData`, `cachedAt`.
* **How It Is Used**: Speeds up compilation of chat-based daily attendance digests.

### 101. `hubspotclaims` (`HubSpotClaim`)
* **Purpose**: Sync item claim locks for background HubSpot bi-directional synchronization.
* **Data Stored**:
  * `workspaceId`, `externalId`, `claimOwner`, `expiresAt`.
* **How It Is Used**: Prevents concurrent sync workers from processing the same HubSpot contact/deal simultaneously.

### 102. `hubspotlocks` (`HubSpotLock`)
* **Purpose**: Global mutex lock for the HubSpot integration pipeline.
* **Data Stored**:
  * `workspaceId`, `lockKey`, `acquiredAt`, `expiresAt`.
* **How It Is Used**: Ensures only one synchronization process runs at a time per workspace.

---

## Module 11: Team Organization, Background Jobs & Reliability

This module contains organizational hierarchy entities, offline sync queues, executive analytics schedules, and system-wide audit logs.

### 103. `departments` (`Department`)
* **Purpose**: Company departments (e.g., Engineering, Human Resources, Design, Sales).
* **Data Stored**:
  * `workspaceId`, `name`, `code`, `description`.
  * `manager`: Reference to `User` acting as department head.
* **How It Is Used**: Primary unit for organizing teams, boards, attendance policies, and approval hierarchies.

### 104. `teams` (`Team`)
* **Purpose**: Sub-teams or functional working groups inside departments.
* **Data Stored**:
  * `workspaceId`, `department`, `name`, `lead`, `members`.
* **How It Is Used**: Allows managers to assign projects and filter workloads by specialized teams.

### 105. `offlinemutationreceipts` (`OfflineMutationReceipt`)
* **Purpose**: Idempotency receipts verifying desktop and web offline action replays.
* **Data Stored**:
  * `_id` (Unique client mutation UUID), `fingerprint`.
  * `state`: `pending`, `completed`, `rejected`.
  * `status`: HTTP status code returned.
  * `expiresAt`: TTL date (document auto-purged by MongoDB after expiry).
* **How It Is Used**: When an offline desktop client reconnects and replays actions, this collection ensures no mutation is executed twice.

### 106. `analyticsreportschedules` (`AnalyticsReportSchedule`)
* **Purpose**: Configures automated recurring email exports of executive analytics dashboards.
* **Data Stored**:
  * `workspaceId`, `name`, `recipients` (array of emails).
  * `frequency`: `daily`, `weekly`, `monthly`.
  * `format`: `xlsx`, `csv`, `pdf`.
  * `hourUtc`: Time of day to dispatch.
  * `filters`: Applied department/project filters.
  * `nextRunAt`, `lastStatus`.
* **How It Is Used**: Processed by the analytics reporting scheduler to generate and email analytics reports.

### 107. `auditlogs` (`AuditLog`)
* **Purpose**: Centralized, module-agnostic audit trail recording critical mutations.
* **Data Stored**:
  * `workspaceId`, `category` (e.g., `PERMISSIONS`, `MILESTONES`, `ORGANIZATION`).
  * `action`, `actor`, `targetId`, `targetType`.
  * `beforeState`, `afterState`, `ipAddress`, `timestamp`.
* **How It Is Used**: Provides enterprise compliance audit trails across the application.

### 108. `superadminauditlogs` (`SuperAdminAuditLog`)
* **Purpose**: High-privilege platform audit trail tracking Super Admin actions.
* **Data Stored**:
  * `adminUser`: Performing super admin.
  * `action`: `WORKSPACE_IMPERSONATED`, `WORKSPACE_DELETED`, `PLAN_MODIFIED`.
  * `targetWorkspace`, `details`, `timestamp`.
* **How It Is Used**: Inspected in the Super Admin dashboard to ensure administrative security and accountability.

### 109. `platformbootstraps` (`PlatformBootstrap`)
* **Purpose**: Database-level markers ensuring one-time seeding and migrations run exactly once.
* **Data Stored**:
  * `migrationKey`: Unique migration or seed task name.
  * `appliedAt`: Timestamp of successful execution.
* **How It Is Used**: Checked by backend startup routines to avoid duplicate database seeds or index rebuilds.

---

## Quick Reference Summary Table

| Module | Primary Collections / Models | Core Business Function |
| :--- | :--- | :--- |
| **1. Workspace & Multi-Tenancy** | `workspaces`, `workspacememberships`, `workspaceinvitations`, `plans` | Tenant isolation, member assignment, and subscription limits. |
| **2. IAM & Access Control** | `users`, `refreshsessions`, `roles`, `accessoverrides`, `accessauditlogs` | Authentication, JWT session rotation, and fine-grained RBAC. |
| **3. Projects & Workflow** | `boards`, `lists`, `cards`, `subtasks`, `comments`, `attachments` | Kanban/Scrum project management, tasks, and task attachments. |
| **4. Milestones & Revenue** | `milestones`, `milestoneapprovals`, `milestonerevenuerecognitions` | Deliverable sign-offs and GAAP revenue recognition. |
| **5. Time Tracking & Monitoring** | `worksessions`, `activityintervals`, `trackingscreenshots`, `trackingagendas` | Desktop app tracking, screenshot captures, and agenda hours. |
| **6. Attendance Management** | `attendancedays`, `attendancesessions`, `attendanceshifts`, `attendanceregularizations` | Daily punch-in/out, geofencing, shifts, and attendance approvals. |
| **7. Leave & Holidays** | `leaverequests`, `leaverequestdays`, `leaveaccrualbuckets`, `leaveledgers`, `holidays` | Leave applications, balance ledgers, holiday calendars, and approval tiers. |
| **8. Sales Module** | `salesrows`, `salescolumns`, `salestabs`, `salestabwatchstates` | Deal tracking spreadsheet, custom columns, and alert triggers. |
| **9. Finance Module** | `financepages` | Executive finance views and revenue metrics. |
| **10. Communications & Chat** | `notifications`, `reminders`, `announcements`, `slackworkspaces` | In-app alerts, reminders, bulletins, and Slack integrations. |
| **11. Organization & Health** | `departments`, `teams`, `offlinemutationreceipts`, `auditlogs` | Department structure, offline deduplication, and system audit logs. |
