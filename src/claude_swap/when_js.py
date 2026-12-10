"""The one JavaScript text of a reset time, shared by the pill card and the fleet panel.

``WHEN_JS`` is put into each page's script. It defines the weekday words, the 12-hour
clock, ``ddmm`` and ``whenAt``: the label of a moment as 'ter 15/12 4:00 AM', or the plain
time '4:00 AM' when the moment is on the same calendar day as ``now`` (a reset today needs
no date). The notification text uses the same shape in ``desktop_notify.local_time``.
"""

WHEN_JS = r"""
const WD=['dom','seg','ter','qua','qui','sex','sáb'];
const clock=d=>{const h=d.getHours()%12||12;return h+':'+String(d.getMinutes()).padStart(2,'0')+' '+(d.getHours()<12?'AM':'PM');};
const clockHour=d=>(d.getHours()%12||12)+' '+(d.getHours()<12?'AM':'PM');
const ddmm=d=>String(d.getDate()).padStart(2,'0')+'/'+String(d.getMonth()+1).padStart(2,'0');
const sameDay=(a,b)=>a.getFullYear()===b.getFullYear()&&a.getMonth()===b.getMonth()&&a.getDate()===b.getDate();
const whenAt=(d,now)=>sameDay(d,now||new Date())?clock(d):WD[d.getDay()]+' '+ddmm(d)+' '+clock(d);
"""
