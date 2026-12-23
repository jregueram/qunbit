import com.dukascopy.api.*;
import com.dukascopy.api.system.*;
import java.util.*;
import java.io.*;
public class DemoQuotes implements IStrategy {
 static PrintStream out=System.out;
 private final Set<Instrument> pairs=new HashSet<>(Arrays.asList(
    Instrument.EURUSD,Instrument.GBPUSD,Instrument.AUDUSD,Instrument.NZDUSD));
 private static volatile boolean streaming;
 public static void main(String[] args) {
  System.setOut(new PrintStream(OutputStream.nullOutputStream()));
  System.setErr(System.out);
  try{
   BufferedReader in=new BufferedReader(new InputStreamReader(System.in,"UTF-8"));
   IClient c=ClientFactory.getDefaultInstance();
   c.connect("https://platform.dukascopy.com/demo/jforex.jnlp",in.readLine(),in.readLine());
   for(int i=0;i<30&&!c.isConnected();i++) Thread.sleep(500);
   if(!c.isConnected()) throw new IOException();
   out.println("CONNECTED_DEMO");
   DemoQuotes app=new DemoQuotes();
   streaming=args.length==1 && args[0].equals("stream");
   c.setSubscribedInstruments(app.pairs);
   c.startStrategy(app);
   if(streaming){
    Thread watch=new Thread(()->{
     try{ while(in.readLine()!=null){} }catch(IOException ignored){}
     System.exit(0);
    });
    watch.setDaemon(true);
    watch.start();
    while(c.isConnected()){Thread.sleep(1500);out.println("HEARTBEAT");}
   }else Thread.sleep(16000);
   c.disconnect();
   System.exit(0);
  }catch(Throwable e){for(;e!=null;e=e.getCause())out.println("ERROR "+e.getClass().getName());System.exit(1);}
 }
 public void onTick(Instrument i,ITick t){
  long age=System.currentTimeMillis()-t.getTime();
  if(age>=0&&age<10000&&t.getBid()>0&&t.getAsk()>=t.getBid()&&Double.isFinite(t.getAsk())&&t.getBidVolume()>0&&t.getAskVolume()>0)
   out.println("QUOTE "+i+" "+t.getTime()+" "+t.getBid()+" "+t.getAsk()+" "+t.getBidVolume()+" "+t.getAskVolume());
 }
 private void bar(Instrument i,IBar b) {
  if(b.getVolume()>0 && b.getClose()>0)
   out.println("BAR "+i+" "+(b.getTime()+300000)+" "+b.getClose());
 }
 public void onStart(IContext c){
  if(!streaming)return;
  long end=System.currentTimeMillis()/300000*300000;
  for(Instrument i:pairs)try{
   for(IBar b:c.getHistory().getBars(i,Period.FIVE_MINS,OfferSide.BID,end-144*300000L,end-300000))
    bar(i,b);
  }catch(JFException e){out.println("HISTORY_UNAVAILABLE "+i);}
 }
 public void onStop(){}
 public void onMessage(IMessage m){}
 public void onAccount(IAccount a){}
 public void onBar(Instrument i,Period p,IBar a,IBar b){if(streaming && p.equals(Period.FIVE_MINS))bar(i,b);}
}