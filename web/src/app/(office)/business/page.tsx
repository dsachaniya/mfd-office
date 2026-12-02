import { redirect } from "next/navigation";

/** /business has no page of its own: it opens the summary. */
export default function BusinessIndex() {
  redirect("/business/summary");
}
