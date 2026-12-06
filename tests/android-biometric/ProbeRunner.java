package ch.investai.terminal;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Intent;
import android.os.Bundle;
import java.util.concurrent.atomic.AtomicReference;

/** Uses a separate package, cookie jar and key namespace; never prompts for a real user's biometric. */
public final class ProbeRunner extends Instrumentation {
    @Override public void onCreate(Bundle args){super.onCreate(args);start();}
    @Override public void onStart(){
        Bundle result=new Bundle();
        Activity activity=null;
        try{
            Intent intent=new Intent(getTargetContext(),BiometricProbe.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            activity=startActivitySync(intent);
            final Activity host=activity;
            AtomicReference<String> failure=new AtomicReference<>();
            runOnMainSync(()->{
                try{
                    BiometricSession session=new BiometricSession(host,"https://invalid.invalid");
                    boolean strong=session.available();
                    if(session.enrolled())throw new AssertionError("Unexpected enrollment");
                    final String[] observed={""};
                    session.start(true,(state,text)->observed[0]=state);
                    if(!(strong?"error":"unavailable").equals(observed[0]))throw new AssertionError("Enrollment without session");
                    session.start(false,(state,text)->observed[0]=state);
                    if(!(strong?"available":"unavailable").equals(observed[0]))throw new AssertionError("Unlock without vault");
                    session.forget();
                    if(session.enrolled())throw new AssertionError("Unexpected vault");
                    result.putString("result","PASS");
                    result.putString("strong",Boolean.toString(strong));
                }catch(Throwable e){failure.set(e.toString());}
                finally{host.finish();}
            });
            if(failure.get()!=null)throw new AssertionError(failure.get());
            finish(Activity.RESULT_OK,result);
        }catch(Throwable e){result.putString("result","FAIL "+e.toString());finish(Activity.RESULT_CANCELED,result);}
    }
}
