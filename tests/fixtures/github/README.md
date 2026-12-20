Recorded GitHub REST issue responses, trimmed to the fields Tremor reads.
Shapes follow the REST "Get an issue" response: `labels` are objects and
`state_reason` is `completed`, `not_planned`, `duplicate`, `reopened` or null.
No test makes a live GitHub call.
