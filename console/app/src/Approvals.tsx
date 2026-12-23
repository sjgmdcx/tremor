import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useState } from "react";
import { type ApprovalItem, type ApprovalList, approve } from "./api";
import {
  Chip,
  Chips,
  Code,
  Empty,
  Page,
  Problem,
  RefreshButton,
  Section,
  Small,
  type Tone,
  Verbatim,
} from "./parts";
import { useLoad } from "./useLoad";
import { useMe } from "./useMe";

export function Approvals() {
  const me = useMe();
  const loaded = useLoad<ApprovalList>("approvals");
  const [open, setOpen] = useState<ApprovalItem | null>(null);
  const list = loaded.data;
  return (
    <Page
      title="Approvals"
      lead={
        list?.fourEyes
          ? "Experiments run only once two different approvers have signed the exact version."
          : "Experiments run only once an approver has signed the exact version."
      }
      actions={<RefreshButton loaded={loaded} />}
    >
      <Problem loaded={loaded} />
      {list && !me.approver && (
        <Alert severity="info">You can read these. You are not on the list of approvers.</Alert>
      )}
      {list?.experiments.length === 0 && (
        <Empty title="No experiments">There are no Experiments in {list.namespace}.</Empty>
      )}
      {list?.experiments.map((item) => (
        <Item key={item.name} item={item} review={() => setOpen(item)} />
      ))}
      {open && (
        <Review
          item={open}
          close={() => setOpen(null)}
          done={() => {
            setOpen(null);
            loaded.reload();
          }}
        />
      )}
    </Page>
  );
}

const STATES: Record<ApprovalItem["state"], { text: string; tone: Tone }> = {
  approved: { text: "Approved", tone: "held" },
  "needs-second": { text: "Needs a second approver", tone: "fault" },
  unapproved: { text: "Not approved", tone: "neutral" },
  invalid: { text: "Not a valid experiment", tone: "refuted" },
};

function Item({ item, review }: { item: ApprovalItem; review: () => void }) {
  const { text, tone } = STATES[item.state];
  const why = item.problem ?? item.message;
  return (
    <Section title={item.name}>
      <Chips>
        <Chip tone={tone}>{text}</Chip>
        {item.state === "approved" && <Chip>{item.phase ?? "Waiting for the runner"}</Chip>}
        {item.signedBy.length > 0 && <Small>Signed by {item.signedBy.join(" and ")}</Small>}
      </Chips>
      {item.hypothesis && <Typography>{item.hypothesis}</Typography>}
      {item.faultType && (
        <Small>
          {item.faultType} in <Code>{item.target}</Code>
          {item.schedule && `, on the schedule ${item.schedule}`}
        </Small>
      )}
      {why && <Small>{why}</Small>}
      <Box>
        <Button
          variant={item.canApprove ? "contained" : "outlined"}
          onClick={review}
          aria-label={`Review ${item.name}`}
        >
          Review
        </Button>
      </Box>
    </Section>
  );
}

function Review({ item, close, done }: {
  item: ApprovalItem;
  close: () => void;
  done: () => void;
}) {
  const me = useMe();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const first = item.signedBy.length === 0;

  const send = () => {
    setBusy(true);
    setProblem(null);
    approve(item.name, item.specHash ?? "", note.trim())
      .then(done)
      .catch((error: Error) => {
        setProblem(error.message);
        setBusy(false);
      });
  };

  return (
    <Dialog open onClose={busy ? undefined : close} fullWidth maxWidth="md" aria-labelledby="review">
      <DialogTitle id="review" variant="h2" sx={{ pt: 3 }}>{item.name}</DialogTitle>
      <DialogContent>
        {item.canApprove && item.schedule && (
          <Alert severity="warning" sx={{ mb: 2 }}>
            One approval covers every run on the schedule {item.schedule}.
          </Alert>
        )}
        {/* Wrapped and in full, so nothing being approved is out of sight. */}
        <Box sx={{ "& pre": { whiteSpace: "pre-wrap" } }}>
          <Verbatim label="The experiment" whole>
            {item.yaml}
          </Verbatim>
        </Box>
        {item.specHash && (
          <Box sx={{ mt: 1.5 }}>
            <Small>
              Version <Code>{item.specHash}</Code>
            </Small>
          </Box>
        )}
        {item.canApprove && first && (
          <TextField
            label="Note (optional)"
            value={note}
            onChange={(event) => setNote(event.target.value)}
            slotProps={{ htmlInput: { maxLength: 2000 } }}
            fullWidth
            sx={{ mt: 2.5 }}
          />
        )}
        {problem && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {problem}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 3 }}>
        <Button onClick={close} disabled={busy}>
          Close
        </Button>
        {item.canApprove && (
          <Button variant="contained" onClick={send} loading={busy}>
            Approve as {me.approver}
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}
