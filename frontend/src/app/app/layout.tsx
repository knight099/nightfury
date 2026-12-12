import "./workspace.css";
import { AppShellV2 } from "@/components/v2/AppShellV2";

export default function V2Layout({ children }: { children: React.ReactNode }) {
  return <AppShellV2>{children}</AppShellV2>;
}
