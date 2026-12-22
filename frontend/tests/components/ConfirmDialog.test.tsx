import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { render, screen, waitFor } from "../test-utils";

function Asker({ onAnswer }: { onAnswer: (confirmed: boolean) => void }) {
  const confirm = useConfirm();
  return (
    <button
      type="button"
      onClick={async () =>
        onAnswer(
          await confirm({
            title: "Delete this series?",
            description: "Its files stay on disk.",
            confirmLabel: "Delete",
            tone: "destructive",
          }),
        )
      }
    >
      Ask
    </button>
  );
}

describe("useConfirm", () => {
  it("names the question and its consequence, and resolves true on yes", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn();
    render(<Asker onAnswer={onAnswer} />);

    await user.click(screen.getByRole("button", { name: "Ask" }));
    expect(
      await screen.findByRole("alertdialog", {
        name: "Delete this series?",
        description: "Its files stay on disk.",
      }),
    ).toBeTruthy();
    expect(onAnswer).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(onAnswer).toHaveBeenCalledWith(true));
  });

  it("resolves false on Cancel and on Escape", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn();
    render(<Asker onAnswer={onAnswer} />);

    await user.click(screen.getByRole("button", { name: "Ask" }));
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(onAnswer).toHaveBeenCalledTimes(1));

    await user.click(await screen.findByRole("button", { name: "Ask" }));
    await screen.findByRole("alertdialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(onAnswer).toHaveBeenCalledTimes(2));
    expect(onAnswer.mock.calls).toEqual([[false], [false]]);
  });
});
