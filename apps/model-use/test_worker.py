from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
import time
import json
import base64
import io
import sys
import sqlite3
from array import array
import math
from PIL import Image, PngImagePlugin
from jsonschema.exceptions import ValidationError

from worker import ACTIONS, MEDIA, execute

sys.path.insert(0, str(MEDIA))
from store import Vault, owner
from signals import Audio


class Provider(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_POST(self):
        self.server.calls+=1
        request=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.last=request
        if getattr(self.server,"redirect",False):
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/new")
            self.end_headers()
            return
        if self.path=="/embeddings":
            result=dict(data=[dict(index=i,embedding=[0.5,0.9]) for i in range(len(request["input"]))])
        elif self.path=="/rerank":
            result=dict(results=[dict(index=1,relevance_score=.8)])
        else:
            content=request["messages"][-1]["content"]
            if isinstance(content,list):
                if hasattr(self.server,"revoke"):
                    self.server.revoke()
                content=content[0]["text"]
            content=json.loads(content)
            value={"fabricated":{"fields":{"name":"a"},"evidence":{"name":[0,1]}},
                   "extract":{"fields":{"name":"a"},"evidence":{"name":[0]}},
                   "check":{"answer":"yes","evidence":[0],"uncertainty":"low"},
                   "bad":{"answer":"yes","evidence":[8],"uncertainty":"low"}}
            answer=json.dumps(value.get(content["instruction"],{"x":1}))
            result={"choices":[{"message":{"content":answer}}]}
        body=json.dumps(dict(result,usage={"total_tokens":42})).encode()
        self.send_response(200)
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Tests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.server=ThreadingHTTPServer(("127.0.0.1",0), Provider)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.server.calls=0
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.material=dict(text="a",expires=time.time()+100,actions=list(ACTIONS))
        self.config=dict(db=str(Path(tmp.name)/"ops.db"),grants=[
            dict(instance_ref="check",identity="owner",default="m",routes=["m"],actions=list(ACTIONS),materials={"orig":self.material})],
            routes={"m":dict(model="t",revision="v1",location="local",max_chars=1000,actions=list(ACTIONS),
                             base_url=f"http://127.0.0.1:{self.server.server_port}")})

    def invoke(self,action,**args):
        return execute(self.config,dict(handler=action,context=dict(instance_ref="check",access_identity="owner"),input=args))

    def test_grants_are_bound_to_instance_and_identity(self):
        for context in (dict(vmcp_id="check",access_identity="owner"),
                        dict(instance_ref="other",access_identity="owner"),
                        dict(instance_ref="check",access_identity="stranger")):
            with self.assertRaises(ValueError):
                execute(self.config,dict(handler="list_models",context=context,input={}))
        self.assertEqual(self.server.calls,0)

    def test_all_actions(self):
        self.assertEqual(len(self.invoke("list_models")["items"]),1)
        route=dict(request_id="r1",evidence=["orig"],question="check",choices=["yes"])
        result=self.invoke("evaluate_signal",**route)
        self.assertEqual(result["result"]["answer"],"yes")
        self.assertEqual(result,self.invoke("get_operation",request_id="r1"))
        self.assertEqual(result,self.invoke("evaluate_signal",**route))
        self.assertEqual(self.server.calls,1)
        with self.assertRaises(ValueError):
            self.invoke("evaluate_signal",**{**route,"question":"bad"})
        wrong=self.invoke("evaluate_signal",**{**route,"question":"bad","request_id":"r2"})
        self.assertEqual(wrong["status"],"invalid_output")
        result=self.invoke("extract_fields",sources=["orig"],question="extract",request_id="r3",
                           output_schema={"type":"object","required":["name","missing"]})
        self.assertEqual(result["result"]["missing"],["missing"])
        result=self.invoke("generate",inputs=[{"text":"input"}],instruction="gen",request_id="r4",output_schema={"type":"object"})
        self.assertEqual(result["result"],{"x":1})
        vec=self.invoke("embed",inputs=[{"text":"a"}],request_id="r5")
        self.assertEqual(vec["result"]["dimension"],2)
        rank=self.invoke("rerank",query={"text":"b"},candidates=[dict(text=s,id=s) for s in "ab"],request_id="r6")
        self.assertEqual(rank["result"]["unprocessed"],["a"])
        self.material["expires"]=0
        with self.assertRaises(ValueError):
            self.invoke("get_operation",request_id="r1")

    def test_exact_source_indices_and_untrusted_provider(self):
        self.config["routes"]["m"]["structured_output"]="json_schema"
        args=dict(sources=["orig"],question="fabricated",request_id="bad-cite",
                  output_schema={"type":"object","properties":{"name":{"type":"string"}}})
        response=self.invoke("extract_fields",**args)
        self.assertEqual(response["status"],"invalid_output")
        schema=self.server.last["response_format"]["json_schema"]["schema"]
        evidence=schema["properties"]["evidence"]["properties"]["name"]
        self.assertEqual(evidence["items"]["enum"],[0])
        self.assertEqual(evidence["maxItems"],1)
        self.assertEqual(response,self.invoke("get_operation",request_id="bad-cite"))
        self.assertEqual(self.server.calls,1)
        self.assertNotIn("result",response)

    def test_uncertain_not_resent(self):
        self.config["routes"]["m"]["base_url"]="http://127.0.0.1:0"
        args=dict(inputs=[{"text":"a"}],request_id="lost")
        self.assertEqual(self.invoke("embed",**args)["status"],"unconfirmed")
        self.assertEqual(self.invoke("embed",**args)["attempts"],1)

    def vision(self):
        path=Path(self.config["db"]).with_name("media.db")
        self.vault=Vault(path)
        self.grant=self.config["grants"][0]
        self.grant["media_store"]=str(path)
        self.route=self.config["routes"]["m"]
        self.route.update(vision=True, structured_output="json_schema")
        self.route["base_url"]+="/v1"
        data=io.BytesIO()
        metadata=PngImagePlugin.PngInfo()
        metadata.add_text("hidden","PRIVATE-METADATA")
        Image.new("RGB",(20,16),"blue").save(data,"PNG",pnginfo=metadata)
        self.raw=data.getvalue()
        self.scope=owner("check","owner")
        self.clip=self.vault.ingest(self.scope,self.raw,60,["vision","analyze"])
        self.args=dict(request_id="vision1",question="check",choices=["yes"],evidence=[self.clip])

    def test_vision_and_replay(self):
        self.vision()
        model,=self.invoke("list_models",modality="image")["items"]
        self.assertIn("image",model["inputs"])
        self.assertEqual(model["actions"],["evaluate_signal"])
        self.assertFalse(self.invoke("list_models",capability="generate",modality="image")["items"])
        r=self.invoke("evaluate_signal",**self.args)
        self.assertEqual(r["result"]["evidence"],[0])
        wire=self.server.last
        question,picture=wire["messages"][1]["content"]
        self.assertEqual(json.loads(question["text"])["available_input_indices"],[0])
        self.assertEqual(picture["type"],"image_url")
        url=picture["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        blob=base64.b64decode(url.split(",",1)[1])
        self.assertNotIn(b"PRIVATE-METADATA",blob)
        with Image.open(io.BytesIO(blob)) as img:
            self.assertEqual(img.getpixel((0,0)),(0,0,255))
        db=Path(self.config["db"]).read_bytes()
        self.assertNotIn(url.encode(),db)
        self.assertNotIn(blob,db)
        self.assertNotIn(self.raw,db)
        self.assertEqual(r,self.invoke("get_operation",request_id="vision1"))
        self.assertEqual(r,self.invoke("evaluate_signal",**self.args))
        self.assertEqual(self.server.calls,1)
        self.assertEqual(self.invoke("evaluate_signal",**{**self.args,"request_id":"wrong","question":"bad"})["status"],"invalid_output")
        self.vault.clean(self.clip)
        with self.assertRaises(ValueError):
            self.invoke("evaluate_signal",**self.args)
        with self.assertRaises(ValueError):
            self.invoke("get_operation",request_id="vision1")
        self.assertEqual(self.server.calls,2)

    def media_grant(self):
        self.vision()
        self.grant.update(instance_ref="inst-model", identity="consumer:inst-model:READER")
        self.model_context = dict(instance_ref="inst-model", access_identity="consumer:inst-model:READER")
        self.caller = dict(instance_ref="inst-media", identity="consumer:inst-media:READER")
        self.media_scope = owner(**self.caller)
        clip = self.vault.ingest(self.media_scope, self.raw, 60, ["vision", "analyze"])
        self.args.update(evidence=[clip])

    def model_call(self, action, **args):
        return execute(self.config, dict(handler=action, context=self.model_context, input=args))

    def test_media_caller_is_operator_only_and_scoped_to_one_consumer(self):
        self.media_grant()
        with self.assertRaises(ValueError):
            self.model_call("evaluate_signal", **self.args)
        with self.assertRaises(ValidationError):
            self.model_call("evaluate_signal", **self.args, media_caller=self.caller)
        self.grant["media_caller"] = self.caller
        for scope, rights in (
            (owner("inst-model", self.grant["identity"]), ["analyze", "vision"]),
            (owner("inst-media", "consumer:inst-media:OTHER"), ["analyze", "vision"]),
            (owner("another", "consumer:another:READER"), ["analyze", "vision"]),
            (self.media_scope, ["analyze"]),
        ):
            foreign = self.vault.ingest(scope, self.raw, 60, rights)
            with self.assertRaises(ValueError):
                self.model_call("evaluate_signal", **dict(self.args, evidence=[foreign]))
        self.assertEqual(self.server.calls, 0)
        result = self.model_call("evaluate_signal", **self.args)
        self.assertEqual(result["result"]["answer"], "yes")
        self.assertNotIn("inst-media", json.dumps([self.server.last, result]))
        self.assertEqual(self.model_call("get_operation", request_id="vision1"), result)
        self.assertEqual(self.model_call("evaluate_signal", **self.args), result)
        with self.assertRaises(ValueError):
            execute(self.config, dict(handler="get_operation", input={"request_id": "vision1"},
                                      context=dict(instance_ref="inst-media", access_identity=self.caller["identity"])))
        del self.grant["media_caller"]
        with self.assertRaises(ValueError):
            self.model_call("get_operation", request_id="vision1")
        with self.assertRaises(ValueError):
            self.model_call("evaluate_signal", **self.args)
        self.assertEqual(self.server.calls, 1)

    def test_invalid_media_caller_cannot_fall_back_to_model_scope(self):
        self.media_grant()
        local = self.vault.ingest(owner("inst-model", self.grant["identity"]), self.raw, 60, ["vision", "analyze"])
        for caller in (None, "", {}, {"instance_ref": "inst-media"}, dict(self.caller, extra=True),
                       dict(self.caller, instance_ref=""), dict(self.caller, identity="consumer:other:READER"),
                       dict(self.caller, identity="consumer:inst-media:OTHER"),
                       dict(self.caller, identity="anonymous:inst-media")):
            self.grant["media_caller"] = caller
            with self.subTest(caller=caller), self.assertRaises(ValueError):
                self.model_call("evaluate_signal", **dict(self.args, evidence=[local]))
            with self.assertRaises(ValueError):
                self.model_call("list_models", modality="image")
        self.assertEqual(self.server.calls, 0)

    def test_media_caller_is_rechecked_before_returning_inference(self):
        self.media_grant()
        self.grant["media_caller"] = self.caller
        self.server.revoke = lambda: self.grant.pop("media_caller")
        with self.assertRaises(ValueError):
            self.model_call("evaluate_signal", **self.args)
        with self.assertRaises(ValueError):
            self.model_call("get_operation", request_id="vision1")
        self.assertEqual(self.server.calls, 1)

    def test_images_reject_external_and_mismatched_grants(self):
        self.vision()
        original=self.route.copy()
        for override in [dict(location="remote"),dict(vision=False),dict(vision=1),
                         *[dict(base_url=url) for url in ("https://example.invalid/v1","http://localhost:80/v1",
                               "http://127.0.0.1:80/v1/","http://127.0.0.1:80/v1?out=1")]]:
            self.route.update(override)
            self.assertFalse(self.invoke("list_models",modality="image")["items"])
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**self.args)
            self.route.update(original)
        for value in [None,"relative.db"]:
            self.grant["media_store"]=value
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**self.args)
        self.grant["media_store"]=str(self.vault.path)
        foreign=self.vault.ingest(owner("other","owner"),self.raw,60,["vision","analyze"])
        partial=self.vault.ingest(self.scope,self.raw,60,["analyze"])
        for evidence in [[foreign],[partial],[self.clip,self.clip],[self.clip,"orig"],[dict(ref=self.clip)],
                         ["https://example.invalid/x.png"],["file:///tmp/image"],["data:image/png;base64,AA"]]:
            with self.assertRaises((ValueError,KeyError)):
                self.invoke("evaluate_signal",**{**self.args,"evidence":evidence})
        self.assertEqual(self.server.calls,0)

    def test_midcall_revocation(self):
        self.vision()
        self.server.revoke=lambda: self.vault.clean(self.clip)
        with self.assertRaises(ValueError):
            self.invoke("evaluate_signal",**self.args)
        with self.assertRaises(ValueError):
            self.invoke("get_operation",request_id="vision1")
        with self.vault.open() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM material").fetchone(),(0,))
        db=sqlite3.connect(self.config["db"])
        try:
            self.assertNotIn("result",json.loads(db.execute("SELECT reply FROM operations").fetchone()[0]))
        finally:
            db.close()

    def test_recheck_expiry_permissions_digest_and_route(self):
        self.vision()
        self.invoke("evaluate_signal",**self.args)
        def rejected():
            with self.assertRaises(ValueError):
                self.invoke("get_operation",request_id="vision1")
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**self.args)
        self.route["vision"]=False
        rejected()
        self.route["vision"]=True
        with self.vault.open() as db:
            db.execute("UPDATE material SET raw=x'00'")
        rejected()
        with self.vault.open() as db:
            db.execute("UPDATE material SET raw=?,permissions=?", (self.raw,'["analyze"]'))
        rejected()
        with self.vault.open() as db:
            db.execute("UPDATE material SET permissions=?,expires=1", ('["analyze","vision"]',))
        rejected()
        self.assertEqual(self.server.calls,1)

    def test_only_static_png_and_limited_pixel_count(self):
        self.vision()
        for shape,kind in [((2049,2048),"PNG"),((20,20),"JPEG"),((20,20),"APNG")]:
            data=io.BytesIO()
            first=Image.new("RGB",shape,"red")
            if kind=="APNG":
                first.save(data,"PNG",save_all=True,append_images=[Image.new("RGB",shape,"blue")],duration=100)
            else:
                first.save(data,kind)
            clip=self.vault.ingest(self.scope,data.getvalue(),60,["analyze","vision"])
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**{**self.args,"evidence":[clip]})
        self.assertEqual(self.server.calls,0)

    def test_vision_no_redirects(self):
        self.vision()
        self.server.redirect=True
        self.assertEqual(self.invoke("evaluate_signal",**self.args)["status"],"unconfirmed")
        self.assertEqual(self.server.calls,1)

    def audio(self):
        self.vision()
        self.route.update(audio=True)
        pcm=array("h",(round(5000*math.sin(i*2*math.pi*440/16000)) for i in range(16000)))
        self.wave=Audio(16000,pcm).wav()
        # Trailing untrusted RIFF data must not be relayed.
        self.sound=self.vault.ingest(self.scope,self.wave+b"PRIVATE",60,["analyze","audio"])
        self.audio_args=dict(request_id="audio",question="check",evidence=[self.sound,"orig"])

    def test_audio_evidence_and_replay(self):
        self.audio()
        models=self.invoke("list_models",modality="audio")["items"]
        self.assertEqual(models[0]["actions"],["evaluate_signal","extract_fields"])
        self.assertFalse(models[0]["limits"]["audio"]["with_image"])
        self.assertFalse(self.invoke("list_models",modality="audio",capability="embed")["items"])
        reply=self.invoke("evaluate_signal",**self.audio_args)
        self.assertEqual(reply["result"]["answer"],"yes")
        self.assertEqual(reply["inputs"],[dict(index=0,modality="audio",checked=[0,1000],gaps=[]),
                                          dict(index=1,modality="text")])
        prompt,attachment=self.server.last["messages"][-1]["content"]
        self.assertEqual(json.loads(prompt["text"])["inputs"],["Attached audio, input index 0","a"])
        self.assertEqual(attachment["type"],"input_audio")
        self.assertEqual(attachment["input_audio"]["format"],"wav")
        self.assertEqual(base64.b64decode(attachment["input_audio"]["data"]),self.wave)
        self.assertNotIn(self.sound,json.dumps(self.server.last))
        db=Path(self.config["db"]).read_bytes()
        self.assertNotIn(self.wave,db)
        self.assertNotIn(base64.b64encode(self.wave),db)
        self.assertEqual(reply,self.invoke("get_operation",request_id="audio"))
        self.assertEqual(reply,self.invoke("evaluate_signal",**self.audio_args))
        self.assertEqual(self.server.calls,1)
        fields=self.invoke("extract_fields",request_id="heard",question="extract",sources=[self.sound],
                           output_schema=dict(type="object",properties={"name":{"type":"string"}}))
        self.assertEqual(fields["result"]["evidence"],{"name":[0]})
        self.vault.clean(self.sound)
        for action,args in [("evaluate_signal",self.audio_args),("get_operation",{"request_id":"audio"}),
                            ("get_operation",{"request_id":"heard"})]:
            with self.assertRaises(ValueError):
                self.invoke(action,**args)
        self.assertEqual(self.server.calls,2)

    def test_audio_fails_closed(self):
        self.audio()
        for rights in [["analyze"],["analyze","voice"]]:
            clip=self.vault.ingest(self.scope,self.wave,60,rights)
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**dict(self.audio_args,evidence=[clip]))
        for material,gaps in [(self.wave,[[110,180]]),
                              (Audio(16000,array("h",[0])*260000).wav(),[]),
                              (Audio(8000,array("h",[0])*8000).wav(),[])]:
            clip=self.vault.ingest(self.scope,material,60,["analyze","audio"],gaps)
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**dict(self.audio_args,evidence=[clip]))
        for forbidden in [[self.clip,self.sound],[self.sound,self.sound],[dict(ref=self.sound)]]:
            with self.assertRaises(ValueError):
                self.invoke("evaluate_signal",**dict(self.audio_args,evidence=forbidden))
        self.route["audio"]=False
        self.assertFalse(self.invoke("list_models",modality="audio")["items"])
        with self.assertRaises(ValueError):
            self.invoke("evaluate_signal",**self.audio_args)
        self.route.update(audio=True,location="remote")
        with self.assertRaises(ValueError):
            self.invoke("evaluate_signal",**self.audio_args)
        self.assertEqual(self.server.calls,0)
        self.route["location"]="local"
        self.server.revoke=lambda: self.vault.clean(self.sound)
        with self.assertRaises(ValueError):
            self.invoke("evaluate_signal",**self.audio_args)
        self.assertEqual(self.server.calls,1)


if __name__=="__main__":
    unittest.main()
