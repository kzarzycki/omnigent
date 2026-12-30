import { cn } from "@/lib/utils";
import { Loader2Icon } from "lucide-react";

// Spins the HTML wrapper, not the svg: see RunningDot for why. The svg stays centered, so it
// spins in place when a container's icon rules resize it.
function Spinner({ className, ...props }: React.ComponentProps<"span">) {
  return (
    <span
      role="status"
      aria-label="Loading"
      className={cn("flex size-4 shrink-0 animate-spin items-center justify-center", className)}
      {...props}
    >
      <Loader2Icon aria-hidden className="size-full shrink-0" />
    </span>
  );
}

export { Spinner };
