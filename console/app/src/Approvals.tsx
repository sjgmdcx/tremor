import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Paper from "@mui/material/Paper";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useState } from "react";
import { type ApprovalItem, type ApprovalList, approve } from "./api";
import { Empty, Page, Problem, RefreshButton } from "./parts";
import { MONO } from "./theme";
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
        <Card key={item.name} item={item} review={() => setOpen(item)} />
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

function describe(item: ApprovalItem): { text: string; tone: string } {
  const signed = `Signed by ${item.signedBy.join(" and ")}.`;
  switch (item.state) {
    case "approved":
      return { text: `${signed} ${item.phase ?? "Waiting for the runner"}`, tone: "held" };
    case "needs-second":
      return { text: `${signed} Needs a second approver`, tone: "fault" };
    case "invalid":
      return { text: "Not a valid experiment", tone: "refuted" };
    default:
      return { text: "Not approved", tone: "neutral" };
  }
}

function Card({ item, review }: { item: ApprovalItem; review: () => void }) {
  const { text, tone } = describe(item);
  return (
    <Paper
      component="section"
      sx={{ p: { xs: 2, md: 3 }, display: "flex", flexWrap: "wrap", gap: 2, alignItems: "center" }}
    >
      <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
        <Typography variant="h2">{item.name}</Typography>
        <Typography sx={{ mt: 0.5 }}>{item.hypothesis}</Typography>
        <Typography variant="body2" color="textSecondary" sx={{ mt: 0.5 }}>
          {item.faultType} in {item.target}
          {item.schedule && `, on the schedule ${item.schedule}`}
        </Typography>
        <Box
          component="span"
          sx={{
            display: "inline-block",
            mt: 1.25,
            px: 1.25,
            py: 0.25,
            borderRadius: 1,
            fontSize: 13,
            fontWeight: 600,
            bgcolor: `var(--${tone}-bg)`,
            color: `var(--${tone})`,
          }}
        >
          {text}
        </Box>
        {(item.problem ?? item.message) && (
          <Typography variant="body2" color="textSecondary" sx={{ mt: 1 }}>
            {item.problem ?? item.message}
          </Typography>
        )}
      </Box>
      <Button
        variant={item.canApprove ? "contained" : "outlined"}
        onClick={review}
        aria-label={`Review ${item.name}`}
      >
        Review
      </Button>
    </Paper>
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
      <DialogTitle id="review">{item.name}</DialogTitle>
      <DialogContent>
        {item.canApprove && item.schedule && (
          <Alert severity="warning" sx={{ mb: 2 }}>
            One approval covers every run on the schedule {item.schedule}.
          </Alert>
        )}
        <Box
          component="pre"
          tabIndex={0}
          aria-label="The experiment"
          sx={{
            m: 0,
            p: 2,
            maxHeight: "50vh",
            overflow: "auto",
            borderRadius: 1,
            bgcolor: "background.default",
            fontFamily: MONO,
            fontSize: 13,
            whiteSpace: "pre-wrap",
          }}
        >
          {item.yaml}
        </Box>
        {item.specHash && (
          <Typography variant="body2" color="textSecondary" sx={{ mt: 1.5 }}>
            Version{" "}
            <Box component="code" sx={{ fontFamily: MONO }}>
              {item.specHash}
            </Box>
          </Typography>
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
      <DialogActions sx={{ p: 2 }}>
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
