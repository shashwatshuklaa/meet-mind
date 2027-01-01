import { useState, type FormEvent } from "react";
import { Plus, Trash2, UserPlus } from "lucide-react";

import {
  ApiError,
  addMember,
  createWorkspace,
  removeMember,
  renameWorkspace,
  updateMemberRole,
} from "../lib/api";
import type { Member, Workspace, WorkspaceRole } from "../types/domain";

interface WorkspacePanelProps {
  workspace: Workspace;
  members: Member[];
  currentUserId: string;
  onWorkspaceCreated: (workspace: Workspace) => void;
  onWorkspaceUpdated: (workspace: Workspace) => void;
  onMembersChanged: () => Promise<void>;
}

export function WorkspacePanel({
  workspace,
  members,
  currentUserId,
  onWorkspaceCreated,
  onWorkspaceUpdated,
  onMembersChanged,
}: WorkspacePanelProps) {
  const isOwner = workspace.role === "owner";
  const [newWorkspaceName, setNewWorkspaceName] = useState("");
  const [renameValue, setRenameValue] = useState(workspace.name);
  const [memberEmail, setMemberEmail] = useState("");
  const [memberRole, setMemberRole] = useState<WorkspaceRole>("viewer");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  async function handleCreateWorkspace(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!newWorkspaceName.trim()) return;
    setError(null);
    setNotice(null);
    try {
      const created = await createWorkspace(newWorkspaceName.trim());
      setNewWorkspaceName("");
      onWorkspaceCreated(created);
      setNotice(`Created workspace "${created.name}".`);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not create workspace.");
    }
  }

  async function handleRename(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!renameValue.trim()) return;
    setError(null);
    setNotice(null);
    try {
      const updated = await renameWorkspace(workspace.id, renameValue.trim());
      onWorkspaceUpdated(updated);
      setNotice("Workspace name updated.");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not rename workspace.");
    }
  }

  async function handleAddMember(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!memberEmail.trim()) return;
    setError(null);
    setNotice(null);
    try {
      await addMember(workspace.id, { email: memberEmail.trim(), role: memberRole });
      setMemberEmail("");
      await onMembersChanged();
      setNotice("Member added to workspace.");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not add member.");
    }
  }

  async function handleRoleChange(userId: string, role: WorkspaceRole) {
    setError(null);
    setNotice(null);
    try {
      await updateMemberRole(workspace.id, userId, role);
      await onMembersChanged();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not update member role.");
    }
  }

  async function handleRemoveMember(userId: string) {
    setError(null);
    setNotice(null);
    try {
      await removeMember(workspace.id, userId);
      await onMembersChanged();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not remove member.");
    }
  }

  return (
    <article className="editorial-sheet">
      <header className="sheet-header">
        <div>
          <p className="editorial-eyebrow">Workspace Settings · {workspace.role}</p>
          <h1 className="sheet-title">{workspace.name}</h1>
        </div>
      </header>

      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <p className="form-success" role="status">
          {notice}
        </p>
      )}

      {isOwner && (
        <section className="detail-section" aria-labelledby="rename-ws-heading">
          <h2 id="rename-ws-heading" className="section-title">
            Rename workspace
          </h2>
          <form className="inline-add-form" onSubmit={handleRename}>
            <input
              type="text"
              value={renameValue}
              aria-label="Workspace name"
              onChange={(e) => setRenameValue(e.target.value)}
            />
            <button type="submit" className="btn btn--secondary btn--sm">
              Save name
            </button>
          </form>
        </section>
      )}

      <section className="detail-section" aria-labelledby="members-heading">
        <h2 id="members-heading" className="section-title">
          Members &amp; Roles
        </h2>
        <ul className="participant-list">
          {members.map((member) => (
            <li key={member.user_id} className="participant-row">
              <div>
                <span className="participant-row__name">
                  {member.display_name}
                  {member.user_id === currentUserId ? " (you)" : ""}
                </span>
                <span className="participant-row__role">{member.email}</span>
              </div>
              <div className="job-row__actions">
                {isOwner ? (
                  <select
                    aria-label={`Role for ${member.email}`}
                    className="role-select"
                    value={member.role}
                    onChange={(e) =>
                      handleRoleChange(member.user_id, e.target.value as WorkspaceRole)
                    }
                  >
                    <option value="viewer">viewer</option>
                    <option value="editor">editor</option>
                    <option value="owner">owner</option>
                  </select>
                ) : (
                  <span className="milestone-tag milestone-tag--light">{member.role}</span>
                )}
                {isOwner && member.user_id !== currentUserId && (
                  <button
                    type="button"
                    className="icon-button"
                    aria-label={`Remove ${member.email}`}
                    onClick={() => handleRemoveMember(member.user_id)}
                  >
                    <Trash2 size={14} aria-hidden="true" />
                  </button>
                )}
              </div>
            </li>
          ))}
        </ul>

        {isOwner && (
          <form className="inline-add-form" onSubmit={handleAddMember}>
            <input
              type="email"
              placeholder="Existing user email"
              aria-label="Member email"
              value={memberEmail}
              onChange={(e) => setMemberEmail(e.target.value)}
            />
            <select
              aria-label="New member role"
              className="role-select"
              value={memberRole}
              onChange={(e) => setMemberRole(e.target.value as WorkspaceRole)}
            >
              <option value="viewer">viewer</option>
              <option value="editor">editor</option>
              <option value="owner">owner</option>
            </select>
            <button type="submit" className="btn btn--secondary btn--sm">
              <UserPlus size={14} aria-hidden="true" />
              Add member
            </button>
          </form>
        )}
      </section>

      <section className="detail-section" aria-labelledby="new-ws-heading">
        <h2 id="new-ws-heading" className="section-title">
          Create another workspace
        </h2>
        <form className="inline-add-form" onSubmit={handleCreateWorkspace}>
          <input
            type="text"
            placeholder="New workspace name"
            aria-label="New workspace name"
            value={newWorkspaceName}
            onChange={(e) => setNewWorkspaceName(e.target.value)}
          />
          <button type="submit" className="btn btn--primary btn--sm">
            <Plus size={14} aria-hidden="true" />
            Create workspace
          </button>
        </form>
      </section>
    </article>
  );
}
