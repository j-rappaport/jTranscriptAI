import { useState } from "react"
import { UserButton } from "@clerk/clerk-react"
import { BrandLogo } from "./App"

const API = import.meta.env.VITE_API_URL

// Shown instead of the app until the signed-in user accepts the current Terms of Service
export default function TermsGate({ version, authHeaders, onAccepted }) {
  const [agreed, setAgreed] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)

  async function accept() {
    setSaving(true)
    setError(null)
    try {
      const headers = await authHeaders()
      const res = await fetch(`${API}/terms/accept`, {
        method: "POST",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ version }),
      })
      if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `Error ${res.status}`)
      onAccepted()
    } catch (e) {
      setError(e.message)
      setSaving(false)
    }
  }

  return (
    <div style={{ fontFamily: "'Public Sans', Arial, sans-serif", minHeight: "100vh", display: "flex", flexDirection: "column" }}>
      <div style={{ background: "#0d2c4f", height: 8 }} />
      <div style={{ background: "#1a4480", padding: "14px 24px", display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <BrandLogo />
        <UserButton />
      </div>

      <div style={{ width: "min(860px, 92vw)", margin: "28px auto", flex: 1, display: "flex", flexDirection: "column", gap: 14, textAlign: "left" }}>
        <div>
          <h2 style={{ margin: "0 0 4px", fontSize: 20, color: "#1b1b1b" }}>Terms of Service</h2>
          <div style={{ fontSize: 13, color: "#555" }}>Please read and accept the Terms of Service to continue.</div>
        </div>

        <iframe
          src={`${API}/terms`}
          title="Terms of Service"
          style={{ width: "100%", height: "60vh", border: "1px solid #c9c9c9", borderRadius: 3, background: "white" }}
        />

        <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 14, cursor: "pointer" }}>
          <input type="checkbox" checked={agreed} onChange={e => setAgreed(e.target.checked)} />
          I have read and agree to the Terms of Service
        </label>

        {error && <div style={{ fontSize: 13, color: "#A32D2D" }}>{error}</div>}

        <div>
          <button
            onClick={accept}
            disabled={!agreed || saving}
            style={{
              padding: "10px 22px", fontSize: 14, fontWeight: 600, borderRadius: 3, border: "none",
              background: agreed && !saving ? "#1a4480" : "#a9aeb1", color: "white",
              cursor: agreed && !saving ? "pointer" : "default",
            }}
          >
            {saving ? "Saving…" : "Accept and continue"}
          </button>
        </div>
      </div>
    </div>
  )
}
