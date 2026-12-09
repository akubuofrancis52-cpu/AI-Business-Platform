import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Button, Switch, Glass } from 'glisse';
import 'glisse/styles.css';

function ServaGlisseControls() {
  const [alerts, setAlerts] = useState(true);
  const [open, setOpen] = useState(false);
  return <section className="serva-glisse-sandbox" aria-label="Glisse control preview">
    <Glass variant="regular" interactive style={{borderRadius:16,padding:18,display:'flex',alignItems:'center',justifyContent:'space-between',gap:18,flexWrap:'wrap'}}>
      <div><strong>Live order alerts</strong><p style={{margin:'5px 0 0',opacity:.72,fontSize:13}}>Glisse Liquid Glass control preview</p></div>
      <div style={{display:'flex',alignItems:'center',gap:14}}>
        <Switch aria-label="Live order alerts" checked={alerts} onCheckedChange={setAlerts}/>
        <Button variant="filled" onClick={()=>setOpen(v=>!v)}>{open?'Preview active':'Preview Glisse'}</Button>
      </div>
    </Glass>
    {open && <p role="status" style={{margin:'10px 4px',fontSize:12}}>Glisse is mounted and responding. Alert preference is preview-only here; it does not alter restaurant order notification settings.</p>}
  </section>;
}

const mount = document.getElementById('serva-glisse-mount');
if (mount) createRoot(mount).render(<ServaGlisseControls/>);
