import { useIdentity } from "../auth/useIdentity";
import { QueryClientProvider } from "@tanstack/react-query";
import { portalQueryClient } from "../api/queryClient";
import { createContext, useContext, useEffect, ReactNode } from "react";
import { getPortalToken, setPortalToken, portalMe, PortalReseller } from "./portalClient";

type PortalAuthState = {
  authed: boolean;
  loading: boolean;
  unavailable: boolean;
  retry: () => void;
  chatId: number | null;
  resellers: PortalReseller[];
  /** Called by the login page after exchanging the one-time token for a session token. */
  finishLogin: (token: string) => Promise<void>;
  logout: () => void;
};

const Ctx = createContext<PortalAuthState>(null as any);
export const usePortalAuth = () => useContext(Ctx);

const clearCache = () => portalQueryClient.clear();

export function PortalAuthProvider({ children }: { children: ReactNode }) {
  useEffect(() => clearCache, []);
  const { user, ...session } = useIdentity("portal_token", getPortalToken, setPortalToken, portalMe, clearCache);
  return <QueryClientProvider client={portalQueryClient}>
    <Ctx.Provider value={{ ...session, authed: !!user, chatId: user?.chat_id ?? null, resellers: user?.resellers ?? [] }}>
      {children}
    </Ctx.Provider>
  </QueryClientProvider>;
}
