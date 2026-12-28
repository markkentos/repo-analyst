import { createRoot } from "react-dom/client"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import "@fontsource-variable/onest"
import "@fontsource-variable/jetbrains-mono"
import "./style.css"
import { App } from "./App"
import { Boundary } from "./ui"

const data = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
      staleTime: 0,
      gcTime: 0,
      refetchOnWindowFocus: false,
      networkMode: "always",
      refetchOnReconnect: true,
    },
  },
})
const root = document.getElementById("root")
if (root)
  createRoot(root).render(
    <QueryClientProvider client={data}>
      <Boundary>
        <App />
      </Boundary>
    </QueryClientProvider>,
  )
