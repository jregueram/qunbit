"""Small, reproducible simulation controls for the comparative research lane."""
import math
import numpy as np


def variational_response(x,theta):
    # RY inputs on two wires, CNOT, trainable RY readout on the target.
    # <Z_target> and <X_target> before readout have these analytic forms.
    a=x[:,0]+theta[0]
    b=x[:,1]+theta[1]
    return np.cos(a)*np.cos(b)*np.cos(theta[2])-np.sin(b)*np.sin(theta[2])


def fit_variational(x,y,t):
    # Classical training on past labels only; a linear readout rescales to the target.
    best=float("inf")
    for a in (0,np.pi/2):
        for b in (0,np.pi/2):
            for c in (0,np.pi/4,np.pi/2):
                theta=(a,b,c)
                z=variational_response(x,theta)
                coef=float((z-z.mean())@(y-y.mean()))/(1+float((z-z.mean())@(z-z.mean())))
                error=np.mean((y-y.mean()-coef*(z-z.mean()))**2)
                if error<best:
                    best=error
                    prediction=y.mean()+coef*(variational_response(t,theta)-z.mean())
    return prediction


def reservoir(closes):
    # Sequential RY input, fixed RZ mixing, then partial reset of a single
    # qubit. Bloch-vector simulation has a cheap exact classical control.
    state=np.array([0.,0.,1.])
    for a,b in zip(closes,closes[1:]):
        angle=math.atan(100*math.log(b/a));c,s=math.cos(angle),math.sin(angle)
        x,y,z=state
        x,z=c*x+s*z,c*z-s*x
        state=.8*np.array([.6*x-.8*y,.8*x+.6*y,z]) + np.array([0.,0.,.2])
    return state.tolist()


def joint_tail(train,test):
    """Two-indicator Born distribution and independent-marginal baseline."""
    thresholds=np.quantile(train,.2,axis=0)
    bits=(train<=thresholds).astype(int)
    counts=np.bincount(bits[:,0]*2+bits[:,1],minlength=4)+1.
    probs=counts/counts.sum()
    # RY on first wire, conditional RY on second, parameters fitted by counts.
    theta=2*np.arcsin(np.sqrt(probs[2:].sum()))
    cond=2*np.arcsin(np.sqrt(probs[3]/probs[2:].sum()))
    born=float(np.sin(theta/2)**2*np.sin(cond/2)**2)
    independent=float(probs[2:].sum()*(probs[1]+probs[3]))
    outcome=np.all(test<=thresholds,axis=1).astype(float)
    return dict(n=len(test),born_brier=float(np.mean((outcome-born)**2)),
                independent_brier=float(np.mean((outcome-independent)**2)),
                empirical_control_probability=float(probs[3]),born_probability=born)


def pauli_z(weights):
    """Single-wire Z expectations from the same ordered Born probabilities or physical counts."""
    n=len(weights)
    if n<2 or n&(n-1) or abs(sum(weights)-1)>1e-8:
        raise ValueError("invalid probability vector")
    return [sum((-w if i&(1<<bit) else w) for i,w in enumerate(weights))
            for bit in range((n-1).bit_length())]
