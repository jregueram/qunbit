package ch.investai.terminal;
import android.app.Activity;
import android.os.Bundle;
import android.util.Log;
public class QwenProbe extends Activity {
 public void onCreate(Bundle b){super.onCreate(b);
  DeviceQwen q=new DeviceQwen(this);
  q.command("install","",(id,state,text,ms)->{Log.i("QunbitQwenProbe",state+" "+text);
   if(state.equals("ready")){
    q.command("ask","{\"id\":\"isolated\",\"question\":\"¿Cuántos francos tengo?\",\"context\":\"Saldo de ejemplo: 75 CHF.\"}",(key,s,t,ms2)->Log.i("QunbitQwenProbe",s+" "+t));
   }});
 }
}
