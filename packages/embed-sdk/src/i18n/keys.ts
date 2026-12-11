/**
 * The chat chrome's translatable strings — flat keys, `{placeholder}`
 * interpolation (see `format` in react/i18n.tsx; no ICU).
 *
 * The SDK ships English defaults (`./en`); a host passes a partial override
 * map via `<NannosProvider strings={…}>`. `nannosStringKeys` exists so a host
 * can build that map mechanically from its own i18n system:
 *
 *   Object.fromEntries(nannosStringKeys.map((k) => [k, t(`nannos.sdk.${k}`)]))
 */
export interface NannosStrings {
  // Panel chrome
  'panel.title': string;
  'panel.close': string;
  'panel.pin': string;
  'panel.unpin': string;
  'panel.newChat': string;
  'panel.history': string;
  'panel.settings': string;

  // Composer
  'composer.placeholder': string;
  'composer.placeholderStreaming': string;
  'composer.send': string;
  'composer.stop': string;
  'composer.attach': string;
  'composer.record': string;
  'composer.recordStop': string;
  'composer.recordPermission': string;
  'composer.recordError': string;
  'composer.readOnly': string;
  'composer.agent': string;
  /** Tooltip body on the agent chip: which agent answers here, and that the
      surface fixes that choice. */
  'composer.agentTooltip': string;

  // Connection status
  'status.connected': string;
  'status.connecting': string;
  'status.disconnected': string;
  'status.unauthenticated': string;
  'status.signIn': string;
  'status.error': string;

  // Thread / conversation list
  'thread.emptyTitle': string;
  'thread.emptyHint': string;
  'thread.continueTitle': string;
  'thread.loadOlder': string;
  'thread.error': string;
  'thread.newConversation': string;
  'thread.activitySteps': string;
  'thread.activityStep': string;
  /** Appended to the folded-steps label so decisions are never silently hidden. */
  'thread.activityApproved': string;
  'thread.activityRejected': string;
  'thread.thinking': string;
  /** The jump-back pill, shown while an interrupt is pending and off-screen.
   *  Inline cards can be scrolled past; this is the way back to one. */
  'thread.pendingOne': string;
  'thread.pendingMany': string;
  'conversations.title': string;
  'conversations.search': string;
  'conversations.hide': string;
  'conversations.show': string;
  'conversations.empty': string;
  'conversations.noMatches': string;
  'conversations.rename': string;
  'conversations.renameLabel': string;
  'conversations.renameError': string;
  'conversations.delete': string;
  'conversations.deleteTitle': string;
  'conversations.deleteBody': string;
  'conversations.deleteConfirm': string;
  'conversations.deleteCancel': string;
  'conversations.deleteError': string;

  // Injected-prompt context chip
  'context.label': string;
  /** Tooltip body: what the chip beside the composer actually means. */
  'context.tooltip': string;

  // HITL approval card
  /** Card heading; `{toolName}` is the tool title(s) awaiting approval. */
  'hitl.title': string;
  /** Batch heading; `{count}` approvals arrived together. Counting beats naming:
   *  three concatenated tool names truncate to nothing useful in a narrow panel. */
  'hitl.titleCount': string;
  'hitl.approve': string;
  'hitl.approveAll': string;
  'hitl.rejectAll': string;
  'hitl.reject': string;
  'hitl.requestChanges': string;
  'hitl.reasonPlaceholder': string;
  'hitl.risk': string;
  'hitl.riskCritical': string;
  'hitl.riskHigh': string;
  'hitl.riskMedium': string;
  'hitl.riskLow': string;
  /** Column headers of the `apply` approval's field diff (field → current → new). */
  'hitl.diff.field': string;
  'hitl.diff.current': string;
  'hitl.diff.new': string;
  /** Self-evident `client_action` kinds, described by the SDK instead of the
   *  agent — a closed enum needs no LLM to explain it, and this way the
   *  sentence is in the user's language. */
  'hitl.clientAction.apply': string;
  'hitl.clientAction.highlight': string;
  'hitl.clientAction.navigate': string;
  'hitl.clientAction.readCurrentPage': string;
  /** {action}: the button's label. */
  'hitl.clientAction.invoke': string;

  // Secondary-authorization prompt (a tool needs the user's consent)
  'auth.title': string;
  /** Heading when the payload named the service the credential belongs to. */
  'auth.titleService': string;
  'auth.body': string;
  'auth.bodyTool': string;
  'auth.action': string;
  'auth.retryHint': string;
  'auth.doneAction': string;
  'auth.retryAction': string;
  /** Walking away from an authorization. Not a refusal the gateway receives —
   *  there is nothing to refuse — but a decision the thread records. */
  'auth.skip': string;
  /** The card once the user is connected (in this window or another). */
  'auth.connectedService': string;
  'auth.connected': string;
  'auth.connectedBody': string;

  // Receipts — what a settled interrupt leaves in the thread. One grammar for
  // both kinds: verb, subject, then dot-separated qualifiers.
  'receipt.approved': string;
  'receipt.rejected': string;
  'receipt.changes': string;
  /** A whole batch in one line; `{approved}` of `{total}` went through. */
  'receipt.batch': string;
  'receipt.batchRejected': string;
  'receipt.authorized': string;
  'receipt.skipped': string;
  /** The same two, for a credential nothing nameable asked for — a
   *  `need-credentials` raised inside the sandbox is reported against `eval`,
   *  and naming that misinforms. */
  'receipt.authorizedAny': string;
  'receipt.skippedAny': string;
  /** The run ended with the request still open — nobody ever answered it. */
  'receipt.undecided': string;
  /** Restored from history: the user typed a reply instead of deciding, so
   *  the prompt's turn moved on with no decision on record. */
  'receipt.answeredInChat': string;
  /** Tail of an authorization receipt: authorizing is the middle of the story. */
  'receipt.retried': string;
  /** Carried only when the risk was High or Critical. */
  'receipt.risk': string;

  // Working / timeline blocks
  'working.title': string;
  'thinking.title': string;

  // Feedback + issue reporting
  'feedback.helpful': string;
  'feedback.notHelpful': string;
  'feedback.prompt': string;
  'report.title': string;
  'report.description': string;
  'report.placeholder': string;
  'report.submit': string;
  'report.cancel': string;
  'report.success': string;
  'report.error': string;

  // Attachments
  'attachments.uploading': string;
  'attachments.failed': string;
  'attachments.remove': string;

  // Per-message actions, export, send mode
  'message.copy': string;
  'message.copied': string;
  'message.copyFailed': string;
  'message.download': string;
  'panel.export': string;
  'export.truncated': string;
  'export.user': string;
  'export.assistant': string;
  'sendMode.heading': string;
  'sendMode.steer': string;
  'sendMode.stopAndSend': string;
  'sendMode.steerHint': string;
  'sendMode.stopAndSendHint': string;
  'sendMode.label': string;
}

/** Every key, for hosts building their override map mechanically. */
export const nannosStringKeys = [
  'panel.title',
  'panel.close',
  'panel.pin',
  'panel.unpin',
  'panel.newChat',
  'panel.history',
  'panel.settings',
  'composer.placeholder',
  'composer.placeholderStreaming',
  'composer.send',
  'composer.stop',
  'composer.attach',
  'composer.record',
  'composer.recordStop',
  'composer.recordPermission',
  'composer.recordError',
  'composer.readOnly',
  'composer.agent',
  'composer.agentTooltip',
  'status.connected',
  'status.connecting',
  'status.disconnected',
  'status.unauthenticated',
  'status.signIn',
  'status.error',
  'thread.emptyTitle',
  'thread.emptyHint',
  'thread.continueTitle',
  'thread.loadOlder',
  'thread.error',
  'thread.newConversation',
  'thread.activitySteps',
  'thread.activityStep',
  'thread.activityApproved',
  'thread.activityRejected',
  'thread.thinking',
  'thread.pendingOne',
  'thread.pendingMany',
  'conversations.title',
  'conversations.search',
  'conversations.hide',
  'conversations.show',
  'conversations.empty',
  'conversations.noMatches',
  'conversations.rename',
  'conversations.renameLabel',
  'conversations.renameError',
  'conversations.delete',
  'conversations.deleteTitle',
  'conversations.deleteBody',
  'conversations.deleteConfirm',
  'conversations.deleteCancel',
  'conversations.deleteError',
  'context.label',
  'context.tooltip',
  'hitl.title',
  'hitl.titleCount',
  'hitl.approve',
  'hitl.reject',
  'hitl.requestChanges',
  'hitl.reasonPlaceholder',
  'hitl.risk',
  'hitl.riskCritical',
  'hitl.riskHigh',
  'hitl.riskMedium',
  'hitl.riskLow',
  'hitl.diff.field',
  'hitl.diff.current',
  'hitl.diff.new',
  'auth.title',
  'auth.titleService',
  'auth.body',
  'auth.bodyTool',
  'auth.action',
  'auth.retryHint',
  'auth.doneAction',
  'auth.retryAction',
  'auth.skip',
  'auth.connectedService',
  'auth.connected',
  'auth.connectedBody',
  'receipt.approved',
  'receipt.rejected',
  'receipt.changes',
  'receipt.batch',
  'receipt.batchRejected',
  'receipt.authorized',
  'receipt.skipped',
  'receipt.authorizedAny',
  'receipt.skippedAny',
  'receipt.undecided',
  'receipt.answeredInChat',
  'receipt.retried',
  'receipt.risk',
  'working.title',
  'thinking.title',
  'feedback.helpful',
  'feedback.notHelpful',
  'feedback.prompt',
  'report.title',
  'report.description',
  'report.placeholder',
  'report.submit',
  'report.cancel',
  'report.success',
  'report.error',
  'attachments.uploading',
  'attachments.failed',
  'attachments.remove',
  'message.copy',
  'message.copied',
  'message.copyFailed',
  'message.download',
  'panel.export',
  'export.truncated',
  'export.user',
  'export.assistant',
  'sendMode.heading',
  'sendMode.steer',
  'sendMode.stopAndSend',
  'sendMode.steerHint',
  'sendMode.stopAndSendHint',
  'sendMode.label',
] as const satisfies readonly (keyof NannosStrings)[];
